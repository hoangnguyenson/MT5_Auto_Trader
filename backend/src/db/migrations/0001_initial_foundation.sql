-- ============================================================================
-- MIGRATION 0001: INITIAL 41-TABLE MULTI-TENANT PRODUCTION FOUNDATION
-- Engine: PostgreSQL 16+
-- Task: TASK 03 — Database Schema & Migrations (Rev 2 Architecture Compliant)
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ============================================================================
-- DOMAIN A: IDENTITY & ACCESS (9 TABLES)
-- ============================================================================

CREATE TABLE public.users (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email VARCHAR(255) NOT NULL,
  email_verified_at TIMESTAMPTZ,
  password_hash TEXT,
  totp_secret_enc BYTEA,
  totp_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING_VERIFICATION',
  entitlement_version INTEGER NOT NULL DEFAULT 1,
  failed_login_count SMALLINT NOT NULL DEFAULT 0,
  locked_until TIMESTAMPTZ,
  last_login_at TIMESTAMPTZ,
  referred_by_user_id UUID REFERENCES public.users(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_users_email UNIQUE (email),
  CONSTRAINT chk_users_email_normalized CHECK (email = lower(btrim(email)) AND position('@' in email) > 1),
  CONSTRAINT chk_users_status CHECK (status IN ('PENDING_VERIFICATION', 'ACTIVE', 'SUSPENDED', 'DEACTIVATED')),
  CONSTRAINT chk_users_no_self_referral CHECK (referred_by_user_id IS NULL OR referred_by_user_id <> id),
  CONSTRAINT chk_users_entitlement_version CHECK (entitlement_version >= 1),
  CONSTRAINT chk_users_failed_login_nonneg CHECK (failed_login_count >= 0)
);

CREATE INDEX idx_users_status ON public.users(status);
CREATE INDEX idx_users_referred_by ON public.users(referred_by_user_id);

CREATE TABLE public.user_profiles (
  user_id UUID PRIMARY KEY REFERENCES public.users(id) ON DELETE CASCADE,
  full_name VARCHAR(160) NOT NULL,
  country_code CHAR(2) NOT NULL DEFAULT 'VN',
  preferred_currency CHAR(3) NOT NULL DEFAULT 'VND',
  locale VARCHAR(10) NOT NULL DEFAULT 'vi-VN',
  timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
  referral_code VARCHAR(24) NOT NULL,
  affiliate_extension_seconds_available BIGINT NOT NULL DEFAULT 0,
  affiliate_extension_seconds_pending BIGINT NOT NULL DEFAULT 0,
  risk_disclosure_accepted_at TIMESTAMPTZ,
  risk_disclosure_version VARCHAR(16),
  telegram_chat_id VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_user_profiles_referral_code UNIQUE (referral_code),
  CONSTRAINT chk_user_profiles_currency CHECK (preferred_currency IN ('VND', 'USD')),
  CONSTRAINT chk_user_profiles_aff_nonneg CHECK (
    affiliate_extension_seconds_available >= 0 AND affiliate_extension_seconds_pending >= 0
  )
);

CREATE TABLE public.roles (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  code VARCHAR(32) NOT NULL,
  name VARCHAR(96) NOT NULL,
  description TEXT NOT NULL,
  is_system BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_roles_code UNIQUE (code)
);

CREATE TABLE public.permissions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  code VARCHAR(96) NOT NULL,
  module VARCHAR(48) NOT NULL,
  description TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_permissions_code UNIQUE (code)
);

CREATE INDEX idx_permissions_module ON public.permissions(module);

CREATE TABLE public.role_permissions (
  role_id UUID NOT NULL REFERENCES public.roles(id) ON DELETE CASCADE,
  permission_id UUID NOT NULL REFERENCES public.permissions(id) ON DELETE CASCADE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (role_id, permission_id)
);

CREATE TABLE public.user_roles (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  role_id UUID NOT NULL REFERENCES public.roles(id) ON DELETE RESTRICT,
  granted_by_user_id UUID REFERENCES public.users(id) ON DELETE SET NULL,
  granted_reason TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_user_roles_user_role UNIQUE (user_id, role_id)
);

CREATE TABLE public.user_sessions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  token_family_id UUID NOT NULL,
  refresh_token_hash CHAR(64) NOT NULL,
  mfa_verified BOOLEAN NOT NULL DEFAULT FALSE,
  ip_address VARCHAR(64) NOT NULL,
  user_agent VARCHAR(512) NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  revoked_at TIMESTAMPTZ,
  revoke_reason VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_user_sessions_refresh_hash UNIQUE (refresh_token_hash),
  CONSTRAINT chk_user_sessions_expiry CHECK (expires_at > created_at)
);

CREATE INDEX idx_user_sessions_user_id ON public.user_sessions(user_id);
CREATE INDEX idx_user_sessions_family ON public.user_sessions(token_family_id);

CREATE TABLE public.auth_verification_tokens (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  token_type VARCHAR(32) NOT NULL,
  token_hash CHAR(64) NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  consumed_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_auth_verif_token_hash UNIQUE (token_hash),
  CONSTRAINT chk_auth_verif_token_type CHECK (
    token_type IN ('EMAIL_VERIFICATION', 'PASSWORD_RESET', 'EMAIL_OTP')
  )
);

CREATE INDEX idx_auth_verif_user_type ON public.auth_verification_tokens(user_id, token_type);

CREATE TABLE public.desktop_auth_handoffs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  handoff_code_hash CHAR(64) NOT NULL,
  hwid_signal_hash CHAR(64) NOT NULL,
  provider VARCHAR(24) NOT NULL,
  require_email_key BOOLEAN NOT NULL DEFAULT FALSE,
  status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
  completed_user_id UUID REFERENCES public.users(id) ON DELETE CASCADE,
  expires_at TIMESTAMPTZ NOT NULL,
  consumed_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_desktop_handoffs_code_hash UNIQUE (handoff_code_hash),
  CONSTRAINT chk_desktop_handoffs_status CHECK (
    status IN ('PENDING', 'COMPLETED', 'CONSUMED', 'EXPIRED')
  )
);

-- ============================================================================
-- DOMAIN B: SUBSCRIPTION, BILLING & AFFILIATE LEDGER (12 TABLES)
-- ============================================================================

CREATE TABLE public.payment_providers (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  code VARCHAR(32) NOT NULL,
  display_name VARCHAR(96) NOT NULL,
  supported_currencies JSONB NOT NULL,
  supports_fixed_duration BOOLEAN NOT NULL,
  supports_native_recurring BOOLEAN NOT NULL,
  supports_off_session_charge BOOLEAN NOT NULL,
  supports_programmatic_refund BOOLEAN NOT NULL,
  supports_partial_refund BOOLEAN NOT NULL,
  is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_payment_providers_code UNIQUE (code)
);

CREATE TABLE public.plans (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  code VARCHAR(32) NOT NULL,
  name VARCHAR(120) NOT NULL,
  description TEXT NOT NULL,
  tier_rank SMALLINT NOT NULL,
  tier_value_weight SMALLINT NOT NULL,
  is_trial_eligible BOOLEAN NOT NULL DEFAULT FALSE,
  trial_days SMALLINT NOT NULL DEFAULT 0,
  grace_period_days SMALLINT NOT NULL DEFAULT 5,
  status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_plans_code UNIQUE (code),
  CONSTRAINT chk_plans_tier_weight_pos CHECK (tier_value_weight > 0),
  CONSTRAINT chk_plans_trial_nonneg CHECK (trial_days >= 0 AND grace_period_days >= 0),
  CONSTRAINT chk_plans_status CHECK (status IN ('ACTIVE', 'ARCHIVED', 'HIDDEN'))
);

CREATE TABLE public.plan_prices (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id UUID NOT NULL REFERENCES public.plans(id) ON DELETE RESTRICT,
  sku_code VARCHAR(32) NOT NULL,
  currency CHAR(3) NOT NULL,
  billing_model VARCHAR(24) NOT NULL,
  interval_months SMALLINT NOT NULL,
  duration_days SMALLINT NOT NULL,
  bonus_days SMALLINT NOT NULL DEFAULT 0,
  amount_minor BIGINT NOT NULL,
  provider_price_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_plan_prices_sku UNIQUE (sku_code),
  CONSTRAINT chk_plan_prices_currency CHECK (currency IN ('VND', 'USD')),
  CONSTRAINT chk_plan_prices_billing_model CHECK (
    billing_model IN ('TRIAL', 'RECURRING', 'FIXED_DURATION')
  ),
  CONSTRAINT chk_plan_prices_interval CHECK (interval_months IN (0, 1, 3, 6, 12)),
  CONSTRAINT chk_plan_prices_duration CHECK (duration_days > 0 AND bonus_days >= 0),
  CONSTRAINT chk_plan_prices_amount_nonneg CHECK (amount_minor >= 0)
);

CREATE UNIQUE INDEX uq_plan_prices_active_matrix
  ON public.plan_prices(plan_id, currency, billing_model, interval_months)
  WHERE is_active = TRUE;

CREATE TABLE public.subscriptions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  plan_id UUID NOT NULL REFERENCES public.plans(id) ON DELETE RESTRICT,
  plan_price_id UUID REFERENCES public.plan_prices(id) ON DELETE RESTRICT,
  billing_model VARCHAR(24) NOT NULL,
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING',
  currency CHAR(3) NOT NULL,
  payment_provider_id UUID REFERENCES public.payment_providers(id) ON DELETE RESTRICT,
  provider_subscription_ref VARCHAR(160),
  auto_renew_authorized BOOLEAN NOT NULL DEFAULT FALSE,
  recurring_consent_at TIMESTAMPTZ,
  current_period_start TIMESTAMPTZ NOT NULL,
  current_period_end TIMESTAMPTZ NOT NULL,
  grace_period_ends_at TIMESTAMPTZ,
  cancel_at_period_end BOOLEAN NOT NULL DEFAULT FALSE,
  cancelled_at TIMESTAMPTZ,
  expired_at TIMESTAMPTZ,
  superseded_by_subscription_id UUID,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_subscriptions_id_user UNIQUE (id, user_id),
  CONSTRAINT fk_subscriptions_superseded_by
    FOREIGN KEY (superseded_by_subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_subscriptions_currency CHECK (currency IN ('VND', 'USD')),
  CONSTRAINT chk_subscriptions_billing_model CHECK (
    billing_model IN ('TRIAL', 'RECURRING', 'FIXED_DURATION')
  ),
  CONSTRAINT chk_subscriptions_status CHECK (
    status IN (
      'PENDING',
      'ACTIVE',
      'PAST_DUE',
      'CANCELLED',
      'EXPIRED',
      'SUSPENDED',
      'REFUNDED',
      'SUPERSEDED'
    )
  ),
  CONSTRAINT chk_subscriptions_period_order CHECK (current_period_end > current_period_start),
  CONSTRAINT chk_subscriptions_fixed_no_autorenew CHECK (
    (billing_model NOT IN ('FIXED_DURATION', 'TRIAL')) OR auto_renew_authorized = FALSE
  ),
  CONSTRAINT chk_subscriptions_recurring_consent CHECK (
    (auto_renew_authorized = FALSE) OR
    (billing_model = 'RECURRING' AND recurring_consent_at IS NOT NULL)
  ),
  CONSTRAINT chk_subscriptions_no_self_supersede CHECK (
    superseded_by_subscription_id IS NULL OR superseded_by_subscription_id <> id
  )
);

CREATE UNIQUE INDEX uq_subscriptions_one_live_per_user
  ON public.subscriptions(user_id)
  WHERE status IN ('ACTIVE', 'PAST_DUE');

CREATE UNIQUE INDEX uq_subscriptions_provider_ref
  ON public.subscriptions(payment_provider_id, provider_subscription_ref)
  WHERE provider_subscription_ref IS NOT NULL;

CREATE INDEX idx_subscriptions_user_status ON public.subscriptions(user_id, status);
CREATE INDEX idx_subscriptions_period_end ON public.subscriptions(status, current_period_end);

CREATE TABLE public.orders (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  plan_id UUID NOT NULL REFERENCES public.plans(id) ON DELETE RESTRICT,
  plan_price_id UUID NOT NULL REFERENCES public.plan_prices(id) ON DELETE RESTRICT,
  subscription_id UUID,
  payment_provider_id UUID NOT NULL REFERENCES public.payment_providers(id) ON DELETE RESTRICT,
  order_number VARCHAR(36) NOT NULL,
  order_type VARCHAR(32) NOT NULL DEFAULT 'INITIAL_CHECKOUT',
  idempotency_key VARCHAR(128) NOT NULL,
  billing_model VARCHAR(24) NOT NULL,
  currency CHAR(3) NOT NULL,
  subtotal_minor BIGINT NOT NULL,
  discount_minor BIGINT NOT NULL DEFAULT 0,
  tax_minor BIGINT NOT NULL DEFAULT 0,
  total_amount_minor BIGINT NOT NULL,
  voucher_code VARCHAR(32),
  provider_checkout_ref VARCHAR(190),
  billing_country CHAR(2) NOT NULL DEFAULT 'VN',
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING',
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_orders_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_orders_order_number UNIQUE (order_number),
  CONSTRAINT uq_orders_user_idempotency UNIQUE (user_id, idempotency_key),
  CONSTRAINT fk_orders_subscription_tenant
    FOREIGN KEY (subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_orders_type CHECK (
    order_type IN ('INITIAL_CHECKOUT', 'RECURRING_RENEWAL', 'PLAN_UPGRADE', 'BILLING_MODEL_SWITCH')
  ),
  CONSTRAINT chk_orders_currency CHECK (currency IN ('VND', 'USD')),
  CONSTRAINT chk_orders_billing_model CHECK (
    billing_model IN ('TRIAL', 'RECURRING', 'FIXED_DURATION')
  ),
  CONSTRAINT chk_orders_status CHECK (
    status IN ('PENDING', 'PAID', 'FAILED', 'EXPIRED', 'CANCELLED', 'REFUNDED')
  ),
  CONSTRAINT chk_orders_amounts_nonneg CHECK (
    subtotal_minor >= 0 AND discount_minor >= 0 AND tax_minor >= 0 AND total_amount_minor >= 0
  ),
  CONSTRAINT chk_orders_amount_math CHECK (
    total_amount_minor = subtotal_minor - discount_minor + tax_minor
  )
);

CREATE INDEX idx_orders_user_created ON public.orders(user_id, created_at DESC);
CREATE INDEX idx_orders_provider_checkout_ref ON public.orders(provider_checkout_ref);

CREATE TABLE public.payment_transactions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  subscription_id UUID,
  payment_provider_id UUID NOT NULL REFERENCES public.payment_providers(id) ON DELETE RESTRICT,
  provider_code VARCHAR(32) NOT NULL,
  provider_transaction_id VARCHAR(190) NOT NULL,
  idempotency_key VARCHAR(128) NOT NULL,
  currency CHAR(3) NOT NULL,
  amount_minor BIGINT NOT NULL,
  fee_minor BIGINT,
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING',
  payment_method_summary VARCHAR(64),
  reporting_usd_fx_rate NUMERIC(14,6),
  reporting_amount_usd_cents BIGINT,
  last_provider_event_at TIMESTAMPTZ,
  paid_at TIMESTAMPTZ,
  failure_code VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_payment_tx_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_payment_tx_provider_ref UNIQUE (provider_code, provider_transaction_id),
  CONSTRAINT uq_payment_tx_user_idempotency UNIQUE (user_id, idempotency_key),
  CONSTRAINT fk_payment_tx_order_tenant
    FOREIGN KEY (order_id, user_id)
    REFERENCES public.orders(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_payment_tx_subscription_tenant
    FOREIGN KEY (subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_payment_tx_currency CHECK (currency IN ('VND', 'USD')),
  CONSTRAINT chk_payment_tx_status CHECK (
    status IN ('PENDING', 'PROCESSING', 'SUCCEEDED', 'FAILED', 'REFUNDED', 'CANCELLED')
  ),
  CONSTRAINT chk_payment_tx_amount_nonneg CHECK (amount_minor >= 0)
);

CREATE INDEX idx_payment_tx_user_created ON public.payment_transactions(user_id, created_at DESC);

CREATE TABLE public.subscription_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  subscription_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  triggered_by_transaction_id UUID,
  event_type VARCHAR(48) NOT NULL,
  from_status VARCHAR(24),
  to_status VARCHAR(24) NOT NULL,
  period_end_before TIMESTAMPTZ,
  period_end_after TIMESTAMPTZ NOT NULL,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_sub_events_subscription_tenant
    FOREIGN KEY (subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_sub_events_tx_tenant
    FOREIGN KEY (triggered_by_transaction_id, user_id)
    REFERENCES public.payment_transactions(id, user_id) ON DELETE RESTRICT
);

CREATE INDEX idx_sub_events_sub_created ON public.subscription_events(subscription_id, created_at);

CREATE TABLE public.payment_webhook_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  payment_provider_id UUID NOT NULL REFERENCES public.payment_providers(id) ON DELETE RESTRICT,
  provider_code VARCHAR(32) NOT NULL,
  provider_event_id VARCHAR(190) NOT NULL,
  payment_transaction_id UUID REFERENCES public.payment_transactions(id) ON DELETE RESTRICT,
  order_id UUID REFERENCES public.orders(id) ON DELETE RESTRICT,
  event_type VARCHAR(96) NOT NULL,
  signature_verified BOOLEAN NOT NULL,
  processing_status VARCHAR(32) NOT NULL DEFAULT 'PROCESSING',
  payload_redacted JSONB NOT NULL DEFAULT '{}'::jsonb,
  payload_sha256 CHAR(64) NOT NULL,
  error_message VARCHAR(255),
  received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  processed_at TIMESTAMPTZ,
  CONSTRAINT uq_webhook_provider_event UNIQUE (provider_code, provider_event_id),
  CONSTRAINT chk_webhook_processing_status CHECK (
    processing_status IN (
      'PROCESSING',
      'SUCCEEDED',
      'IGNORED_DUPLICATE',
      'IGNORED_STALE',
      'QUARANTINED_MISMATCH',
      'FAILED'
    )
  )
);

CREATE TABLE public.payment_provider_customers (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  payment_provider_id UUID NOT NULL REFERENCES public.payment_providers(id) ON DELETE RESTRICT,
  provider_customer_id VARCHAR(190) NOT NULL,
  currency CHAR(3) NOT NULL,
  has_active_recurring_mandate BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_ppc_user_provider_currency UNIQUE (user_id, payment_provider_id, currency),
  CONSTRAINT uq_ppc_provider_customer UNIQUE (payment_provider_id, provider_customer_id),
  CONSTRAINT chk_ppc_currency CHECK (currency IN ('VND', 'USD'))
);

CREATE TABLE public.invoices (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  order_id UUID NOT NULL,
  payment_transaction_id UUID NOT NULL,
  subscription_id UUID,
  invoice_number VARCHAR(36) NOT NULL,
  currency CHAR(3) NOT NULL,
  subtotal_minor BIGINT NOT NULL,
  discount_minor BIGINT NOT NULL,
  tax_minor BIGINT NOT NULL,
  total_minor BIGINT NOT NULL,
  customer_name_snapshot VARCHAR(160) NOT NULL,
  customer_email_snapshot VARCHAR(255) NOT NULL,
  customer_country_snapshot CHAR(2) NOT NULL,
  line_items JSONB NOT NULL,
  pdf_object_key VARCHAR(255),
  status VARCHAR(24) NOT NULL DEFAULT 'ISSUED',
  issued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_invoices_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_invoices_tx UNIQUE (payment_transaction_id),
  CONSTRAINT uq_invoices_number UNIQUE (invoice_number),
  CONSTRAINT fk_invoices_order_tenant
    FOREIGN KEY (order_id, user_id)
    REFERENCES public.orders(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_invoices_tx_tenant
    FOREIGN KEY (payment_transaction_id, user_id)
    REFERENCES public.payment_transactions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_invoices_subscription_tenant
    FOREIGN KEY (subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_invoices_currency CHECK (currency IN ('VND', 'USD')),
  CONSTRAINT chk_invoices_status CHECK (status IN ('ISSUED', 'VOID', 'REFUNDED'))
);

CREATE TABLE public.payment_refunds (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  payment_transaction_id UUID NOT NULL,
  invoice_id UUID,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  approved_by_user_id UUID REFERENCES public.users(id) ON DELETE RESTRICT,
  provider_code VARCHAR(32) NOT NULL,
  provider_refund_id VARCHAR(190),
  idempotency_key VARCHAR(128) NOT NULL,
  currency CHAR(3) NOT NULL,
  amount_minor BIGINT NOT NULL,
  reason VARCHAR(255) NOT NULL,
  status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
  affiliate_seconds_clawed_back BIGINT NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  completed_at TIMESTAMPTZ,
  CONSTRAINT uq_payment_refunds_idempotency UNIQUE (idempotency_key),
  CONSTRAINT fk_payment_refunds_tx_tenant
    FOREIGN KEY (payment_transaction_id, user_id)
    REFERENCES public.payment_transactions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_payment_refunds_invoice_tenant
    FOREIGN KEY (invoice_id, user_id)
    REFERENCES public.invoices(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_payment_refunds_currency CHECK (currency IN ('VND', 'USD')),
  CONSTRAINT chk_payment_refunds_amount_pos CHECK (amount_minor > 0),
  CONSTRAINT chk_payment_refunds_status CHECK (
    status IN (
      'PENDING',
      'PROCESSING',
      'PENDING_MANUAL_SETTLEMENT',
      'SUCCEEDED',
      'FAILED',
      'CANCELLED'
    )
  )
);

CREATE UNIQUE INDEX uq_payment_refunds_provider_ref
  ON public.payment_refunds(provider_code, provider_refund_id)
  WHERE provider_refund_id IS NOT NULL;

CREATE TABLE public.affiliate_credit_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  referred_user_id UUID REFERENCES public.users(id) ON DELETE RESTRICT,
  source_order_id UUID REFERENCES public.orders(id) ON DELETE RESTRICT,
  source_payment_transaction_id UUID REFERENCES public.payment_transactions(id) ON DELETE RESTRICT,
  source_payment_refund_id UUID REFERENCES public.payment_refunds(id) ON DELETE RESTRICT,
  target_subscription_id UUID,
  event_type VARCHAR(24) NOT NULL,
  delta_base_seconds BIGINT NOT NULL,
  applied_extension_seconds BIGINT NOT NULL DEFAULT 0,
  balance_after_base_seconds BIGINT NOT NULL,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_aff_events_target_sub_tenant
    FOREIGN KEY (target_subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_aff_events_type CHECK (event_type IN ('EARNED', 'REDEEMED', 'CLAWED_BACK')),
  CONSTRAINT chk_aff_events_balance_nonneg CHECK (balance_after_base_seconds >= 0)
);

CREATE UNIQUE INDEX uq_aff_earned_tx
  ON public.affiliate_credit_events(source_payment_transaction_id)
  WHERE event_type = 'EARNED';

CREATE UNIQUE INDEX uq_aff_clawback_refund
  ON public.affiliate_credit_events(source_payment_refund_id)
  WHERE event_type = 'CLAWED_BACK';

CREATE INDEX idx_aff_events_user_time
  ON public.affiliate_credit_events(user_id, created_at DESC);

-- ============================================================================
-- DOMAIN C: ENTITLEMENTS (3 TABLES)
-- ============================================================================

CREATE TABLE public.entitlement_features (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  code VARCHAR(64) NOT NULL,
  name VARCHAR(120) NOT NULL,
  description TEXT NOT NULL,
  value_type VARCHAR(24) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_entitlement_features_code UNIQUE (code),
  CONSTRAINT chk_entitlement_features_vtype CHECK (
    value_type IN ('BOOLEAN', 'INTEGER', 'DECIMAL', 'JSON', 'JSON_ARRAY', 'STRING')
  )
);

CREATE TABLE public.entitlements (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id UUID NOT NULL REFERENCES public.plans(id) ON DELETE CASCADE,
  feature_id UUID NOT NULL REFERENCES public.entitlement_features(id) ON DELETE RESTRICT,
  bool_value BOOLEAN,
  int_value INTEGER,
  decimal_value NUMERIC(12,4),
  json_value JSONB,
  string_value VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_entitlements_plan_feature UNIQUE (plan_id, feature_id)
);

CREATE TABLE public.subscription_entitlement_snapshots (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  subscription_id UUID,
  entitlement_version INTEGER NOT NULL,
  effective_status VARCHAR(28) NOT NULL,
  can_execute_new_trades BOOLEAN NOT NULL,
  allow_demo_mt5 BOOLEAN NOT NULL,
  allow_real_mt5 BOOLEAN NOT NULL,
  max_demo_mt5_accounts SMALLINT NOT NULL,
  max_real_mt5_accounts SMALLINT NOT NULL,
  max_activated_devices SMALLINT NOT NULL,
  max_execution_agents SMALLINT NOT NULL,
  max_lot_size NUMERIC(8,2),
  allowed_strategies JSONB NOT NULL,
  allowed_categories JSONB NOT NULL,
  allow_ai_18d BOOLEAN NOT NULL,
  allow_prop_firm_shield BOOLEAN NOT NULL,
  max_backtest_days INTEGER NOT NULL,
  support_tier VARCHAR(24) NOT NULL,
  compiled_features JSONB NOT NULL,
  valid_from TIMESTAMPTZ NOT NULL,
  valid_until TIMESTAMPTZ,
  is_current BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_ent_snapshots_user_ver UNIQUE (user_id, entitlement_version),
  CONSTRAINT fk_ent_snapshots_sub_tenant
    FOREIGN KEY (subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX uq_entitlement_snapshot_current
  ON public.subscription_entitlement_snapshots(user_id)
  WHERE is_current = TRUE;

-- ============================================================================
-- DOMAIN D: LICENSE & CRYPTOGRAPHIC DEVICE MANAGEMENT (6 TABLES)
-- ============================================================================

CREATE TABLE public.licenses (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  current_subscription_id UUID,
  license_code VARCHAR(32) NOT NULL,
  is_primary BOOLEAN NOT NULL DEFAULT TRUE,
  status VARCHAR(24) NOT NULL DEFAULT 'ACTIVE',
  max_devices SMALLINT NOT NULL DEFAULT 1,
  device_replacements_used_month SMALLINT NOT NULL DEFAULT 0,
  replacement_window_month CHAR(7),
  revoked_at TIMESTAMPTZ,
  revoked_reason VARCHAR(255),
  expires_at TIMESTAMPTZ NOT NULL,
  last_validated_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_licenses_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_licenses_code UNIQUE (license_code),
  CONSTRAINT fk_licenses_subscription_tenant
    FOREIGN KEY (current_subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_licenses_status CHECK (status IN ('ACTIVE', 'EXPIRED', 'SUSPENDED', 'REVOKED')),
  CONSTRAINT chk_licenses_max_devices CHECK (max_devices >= 0)
);

CREATE UNIQUE INDEX uq_licenses_primary_per_user
  ON public.licenses(user_id)
  WHERE is_primary = TRUE;

CREATE TABLE public.license_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  license_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  subscription_id UUID,
  event_type VARCHAR(48) NOT NULL,
  from_status VARCHAR(24),
  to_status VARCHAR(24) NOT NULL,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_license_events_license_tenant
    FOREIGN KEY (license_id, user_id)
    REFERENCES public.licenses(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_license_events_sub_tenant
    FOREIGN KEY (subscription_id, user_id)
    REFERENCES public.subscriptions(id, user_id) ON DELETE RESTRICT
);

CREATE INDEX idx_license_events_license_created ON public.license_events(license_id, created_at);

CREATE TABLE public.devices (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  device_label VARCHAR(120) NOT NULL,
  public_key_pem TEXT NOT NULL,
  public_key_fingerprint CHAR(64) NOT NULL,
  hwid_signal_hash CHAR(64) NOT NULL,
  os_version VARCHAR(96) NOT NULL,
  status VARCHAR(24) NOT NULL DEFAULT 'ACTIVE',
  last_ip VARCHAR(64),
  last_seen_at TIMESTAMPTZ,
  deactivated_at TIMESTAMPTZ,
  revoked_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_devices_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_devices_pubkey_fingerprint UNIQUE (public_key_fingerprint),
  CONSTRAINT chk_devices_status CHECK (
    status IN ('ACTIVE', 'DEACTIVATED', 'REVOKED', 'REPLACED')
  )
);

CREATE INDEX idx_devices_user_status ON public.devices(user_id, status);

CREATE TABLE public.device_sessions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  device_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  token_family_id UUID NOT NULL,
  refresh_token_hash CHAR(64) NOT NULL,
  ip_address VARCHAR(64) NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  last_refreshed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  revoked_at TIMESTAMPTZ,
  revoke_reason VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_device_sessions_refresh_hash UNIQUE (refresh_token_hash),
  CONSTRAINT fk_device_sessions_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id) ON DELETE CASCADE
);

CREATE INDEX idx_device_sessions_device ON public.device_sessions(device_id);

CREATE TABLE public.license_activations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  license_id UUID NOT NULL,
  device_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  status VARCHAR(24) NOT NULL DEFAULT 'ACTIVE',
  activated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  last_revalidated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  deactivated_at TIMESTAMPTZ,
  revoked_at TIMESTAMPTZ,
  termination_reason VARCHAR(160),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_license_activations_id_user UNIQUE (id, user_id),
  CONSTRAINT fk_license_activations_license_tenant
    FOREIGN KEY (license_id, user_id)
    REFERENCES public.licenses(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_license_activations_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_license_activations_status CHECK (
    status IN ('ACTIVE', 'DEACTIVATED', 'REVOKED', 'EXPIRED')
  )
);

CREATE UNIQUE INDEX uq_license_activations_active_pair
  ON public.license_activations(license_id, device_id)
  WHERE status = 'ACTIVE';

CREATE INDEX idx_license_activations_license_status
  ON public.license_activations(license_id, status);

CREATE TABLE public.device_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  device_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  license_id UUID,
  event_type VARCHAR(48) NOT NULL,
  ip_address VARCHAR(64),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_device_events_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_device_events_license_tenant
    FOREIGN KEY (license_id, user_id)
    REFERENCES public.licenses(id, user_id) ON DELETE RESTRICT
);

CREATE INDEX idx_device_events_device_created ON public.device_events(device_id, created_at);

-- ============================================================================
-- DOMAIN E: MT5 AGENT & TRADING ACCOUNTS (5 TABLES)
-- ============================================================================

CREATE TABLE public.agents (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  device_id UUID NOT NULL,
  license_activation_id UUID,
  agent_instance_key VARCHAR(64) NOT NULL DEFAULT 'primary',
  agent_version VARCHAR(32) NOT NULL,
  protocol_version SMALLINT NOT NULL DEFAULT 1,
  status VARCHAR(24) NOT NULL DEFAULT 'OFFLINE',
  mt5_terminal_running BOOLEAN NOT NULL DEFAULT FALSE,
  broker_connected BOOLEAN NOT NULL DEFAULT FALSE,
  algo_trading_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  shutdown_policy VARCHAR(32) NOT NULL DEFAULT 'DRAIN_AND_PROTECT',
  last_heartbeat_at TIMESTAMPTZ,
  last_error_code VARCHAR(64),
  last_error_message VARCHAR(255),
  connection_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_agents_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_agents_device_instance UNIQUE (device_id, agent_instance_key),
  CONSTRAINT fk_agents_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id) ON DELETE RESTRICT,
  -- PostgreSQL 16 column-targeted composite ON DELETE SET NULL (HIGH-01)
  CONSTRAINT fk_agents_activation_tenant
    FOREIGN KEY (license_activation_id, user_id)
    REFERENCES public.license_activations(id, user_id)
    ON DELETE SET NULL (license_activation_id),
  CONSTRAINT chk_agents_status CHECK (
    status IN ('ONLINE', 'DEGRADED', 'OFFLINE', 'SUSPENDED', 'REVOKED')
  ),
  CONSTRAINT chk_agents_shutdown_policy CHECK (
    shutdown_policy IN (
      'DRAIN_AND_PROTECT',
      'PAUSE_ONLY',
      'FLATTEN_BOT_ON_KILL_SWITCH',
      'CLOSE_BOT_POSITIONS_MARKET',
      'LEAVE_AT_BROKER_SL_TP'
    )
  )
);

CREATE INDEX idx_agents_user_status ON public.agents(user_id, status);

-- Zero password columns by design (ADR-004: Zero Cloud Custody of MT5 Trading Passwords)
CREATE TABLE public.mt5_accounts (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  agent_id UUID,
  device_id UUID,
  license_id UUID,
  mt5_login VARCHAR(24) NOT NULL,
  broker_name VARCHAR(96) NOT NULL,
  broker_server VARCHAR(128) NOT NULL,
  account_mode VARCHAR(12) NOT NULL,
  account_currency VARCHAR(10) NOT NULL DEFAULT 'USD',
  is_prop_firm BOOLEAN NOT NULL DEFAULT FALSE,
  prop_firm_profile VARCHAR(32) NOT NULL DEFAULT 'AUTO_DETECT',
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING_AGENT_PROOF',
  ownership_verified_at TIMESTAMPTZ,
  connection_state VARCHAR(28) NOT NULL DEFAULT 'OFFLINE',
  latest_balance NUMERIC(18,2) NOT NULL DEFAULT 0,
  latest_equity NUMERIC(18,2) NOT NULL DEFAULT 0,
  floating_pnl NUMERIC(18,2) NOT NULL DEFAULT 0,
  daily_dd_pct NUMERIC(6,2) NOT NULL DEFAULT 0,
  overall_dd_pct NUMERIC(6,2) NOT NULL DEFAULT 0,
  open_bot_positions SMALLINT NOT NULL DEFAULT 0,
  last_synced_at TIMESTAMPTZ,
  unbound_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_mt5_accounts_id_user UNIQUE (id, user_id),
  -- PostgreSQL 16 column-targeted composite ON DELETE SET NULL (HIGH-01)
  CONSTRAINT fk_mt5_accounts_agent_tenant
    FOREIGN KEY (agent_id, user_id)
    REFERENCES public.agents(id, user_id)
    ON DELETE SET NULL (agent_id),
  CONSTRAINT fk_mt5_accounts_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id)
    ON DELETE SET NULL (device_id),
  CONSTRAINT fk_mt5_accounts_license_tenant
    FOREIGN KEY (license_id, user_id)
    REFERENCES public.licenses(id, user_id)
    ON DELETE SET NULL (license_id),
  CONSTRAINT chk_mt5_accounts_mode CHECK (account_mode IN ('DEMO', 'REAL')),
  CONSTRAINT chk_mt5_accounts_status CHECK (
    status IN ('PENDING_AGENT_PROOF', 'ACTIVE', 'SUSPENDED_QUOTA', 'UNBOUND', 'SUSPENDED')
  )
);

CREATE UNIQUE INDEX uq_mt5_accounts_active_login_server
  ON public.mt5_accounts(mt5_login, broker_server)
  WHERE status = 'ACTIVE';

CREATE INDEX idx_mt5_accounts_user_status ON public.mt5_accounts(user_id, status);

CREATE TABLE public.trading_configurations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  mt5_account_id UUID NOT NULL,
  config_version INTEGER NOT NULL DEFAULT 1,
  auto_trade_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  strategy_method VARCHAR(64) NOT NULL DEFAULT 'AI_SUPER_SYNTHESIS',
  entry_timeframe VARCHAR(16) NOT NULL DEFAULT 'M15',
  symbols JSONB NOT NULL DEFAULT '[]'::jsonb,
  risk_per_trade_pct NUMERIC(5,2) NOT NULL DEFAULT 1.00,
  max_lot_cap NUMERIC(8,2) NOT NULL DEFAULT 1.00,
  max_open_trades SMALLINT NOT NULL DEFAULT 2,
  max_daily_dd_pct NUMERIC(5,2) NOT NULL DEFAULT 5.00,
  max_total_dd_pct NUMERIC(5,2) NOT NULL DEFAULT 10.00,
  kill_switch_scope VARCHAR(32) NOT NULL DEFAULT 'BOT_POSITIONS_ONLY',
  kill_switch_latched BOOLEAN NOT NULL DEFAULT FALSE,
  parameters_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_trading_configs_mt5_account UNIQUE (mt5_account_id),
  CONSTRAINT fk_trading_configs_mt5_tenant
    FOREIGN KEY (mt5_account_id, user_id)
    REFERENCES public.mt5_accounts(id, user_id) ON DELETE CASCADE,
  CONSTRAINT chk_trading_configs_risk CHECK (risk_per_trade_pct > 0 AND risk_per_trade_pct <= 20),
  CONSTRAINT chk_trading_configs_lot CHECK (max_lot_cap > 0 AND max_lot_cap <= 100),
  CONSTRAINT chk_trading_configs_open_trades CHECK (max_open_trades >= 0 AND max_open_trades <= 50),
  CONSTRAINT chk_trading_configs_kill_scope CHECK (
    kill_switch_scope IN ('BOT_POSITIONS_ONLY', 'ALL_ACCOUNT_POSITIONS')
  )
);

CREATE TABLE public.agent_heartbeats (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  agent_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  device_id UUID NOT NULL,
  mt5_account_id UUID,
  agent_version VARCHAR(32) NOT NULL,
  engine_state VARCHAR(32) NOT NULL,
  terminal_running BOOLEAN NOT NULL,
  broker_connected BOOLEAN NOT NULL,
  equity_snapshot NUMERIC(18,2),
  open_positions_count SMALLINT NOT NULL DEFAULT 0,
  latency_ms INTEGER,
  ip_address VARCHAR(64),
  recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_agent_heartbeats_agent_tenant
    FOREIGN KEY (agent_id, user_id)
    REFERENCES public.agents(id, user_id) ON DELETE CASCADE,
  CONSTRAINT fk_agent_heartbeats_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id) ON DELETE CASCADE,
  CONSTRAINT fk_agent_heartbeats_mt5_tenant
    FOREIGN KEY (mt5_account_id, user_id)
    REFERENCES public.mt5_accounts(id, user_id)
    ON DELETE SET NULL (mt5_account_id)
);

CREATE INDEX idx_agent_heartbeats_agent_time
  ON public.agent_heartbeats(agent_id, recorded_at DESC);

CREATE TABLE public.agent_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  agent_id UUID NOT NULL,
  mt5_account_id UUID,
  event_uuid UUID NOT NULL,
  event_type VARCHAR(48) NOT NULL,
  severity VARCHAR(16) NOT NULL DEFAULT 'INFO',
  client_order_id VARCHAR(32),
  mt5_ticket BIGINT,
  mt5_retcode INTEGER,
  summary VARCHAR(255) NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  occurred_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_agent_events_uuid UNIQUE (event_uuid),
  CONSTRAINT fk_agent_events_agent_tenant
    FOREIGN KEY (agent_id, user_id)
    REFERENCES public.agents(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_agent_events_mt5_tenant
    FOREIGN KEY (mt5_account_id, user_id)
    REFERENCES public.mt5_accounts(id, user_id)
    ON DELETE SET NULL (mt5_account_id),
  CONSTRAINT chk_agent_events_severity CHECK (severity IN ('INFO', 'WARN', 'ERROR', 'CRITICAL'))
);

CREATE INDEX idx_agent_events_user_occurred
  ON public.agent_events(user_id, occurred_at DESC);

-- ============================================================================
-- DOMAIN F: EXECUTION JOBS (2 TABLES)
-- ============================================================================

CREATE TABLE public.execution_jobs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  agent_id UUID NOT NULL,
  device_id UUID NOT NULL,
  mt5_account_id UUID NOT NULL,
  idempotency_key VARCHAR(128) NOT NULL,
  job_type VARCHAR(48) NOT NULL,
  strategy_id VARCHAR(64) NOT NULL DEFAULT 'SYSTEM_CONTROL',
  config_version INTEGER NOT NULL DEFAULT 1,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  status VARCHAR(24) NOT NULL DEFAULT 'CREATED',
  attempt_count SMALLINT NOT NULL DEFAULT 0,
  max_attempts SMALLINT NOT NULL DEFAULT 1,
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
  CONSTRAINT uq_execution_jobs_id_user UNIQUE (id, user_id),
  CONSTRAINT uq_execution_jobs_user_idempotency UNIQUE (user_id, idempotency_key),
  CONSTRAINT fk_execution_jobs_agent_tenant
    FOREIGN KEY (agent_id, user_id)
    REFERENCES public.agents(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_execution_jobs_device_tenant
    FOREIGN KEY (device_id, user_id)
    REFERENCES public.devices(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT fk_execution_jobs_mt5_tenant
    FOREIGN KEY (mt5_account_id, user_id)
    REFERENCES public.mt5_accounts(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_execution_jobs_type CHECK (
    job_type IN (
      'START_AUTO_TRADE',
      'STOP_AUTO_TRADE',
      'APPLY_CONFIG',
      'KILL_SWITCH_FLATTEN_BOT',
      'KILL_SWITCH_FLATTEN_ALL',
      'CLOSE_BOT_POSITION',
      'RECONCILE_ACCOUNT'
    )
  ),
  CONSTRAINT chk_execution_jobs_status CHECK (
    status IN (
      'CREATED',
      'QUEUED',
      'DELIVERED',
      'ACKNOWLEDGED',
      'VALIDATING',
      'EXECUTING',
      'SUCCEEDED',
      'FAILED',
      'UNKNOWN',
      'CANCELLED',
      'EXPIRED'
    )
  )
);

CREATE INDEX idx_execution_jobs_agent_status
  ON public.execution_jobs(agent_id, status, created_at);

CREATE TABLE public.execution_job_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  job_id UUID NOT NULL,
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  from_status VARCHAR(24),
  to_status VARCHAR(24) NOT NULL,
  actor_type VARCHAR(24) NOT NULL,
  reason VARCHAR(255),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT fk_execution_job_events_job_tenant
    FOREIGN KEY (job_id, user_id)
    REFERENCES public.execution_jobs(id, user_id) ON DELETE RESTRICT,
  CONSTRAINT chk_execution_job_events_actor CHECK (
    actor_type IN ('USER', 'AGENT', 'SYSTEM', 'ADMIN')
  )
);

CREATE INDEX idx_execution_job_events_job_created
  ON public.execution_job_events(job_id, created_at);

-- ============================================================================
-- DOMAIN G: AUDIT, ADMINISTRATION, NOTIFICATIONS & AGENT RELEASES (4 TABLES)
-- ============================================================================

CREATE TABLE public.audit_logs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  seq_no BIGINT NOT NULL,
  actor_user_id UUID,
  actor_role VARCHAR(24) NOT NULL,
  tenant_user_id UUID,
  action VARCHAR(96) NOT NULL,
  target_type VARCHAR(48) NOT NULL,
  target_id VARCHAR(128) NOT NULL,
  reason TEXT,
  before_state JSONB,
  after_state JSONB,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  ip_address VARCHAR(64),
  user_agent VARCHAR(512),
  request_id VARCHAR(64) NOT NULL,
  prev_hash CHAR(64) NOT NULL,
  entry_hash CHAR(64) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_audit_logs_seq_no UNIQUE (seq_no),
  CONSTRAINT uq_audit_logs_entry_hash UNIQUE (entry_hash)
);

CREATE INDEX idx_audit_logs_tenant_created ON public.audit_logs(tenant_user_id, created_at DESC);
CREATE INDEX idx_audit_logs_actor_created ON public.audit_logs(actor_user_id, created_at DESC);

CREATE TABLE public.admin_actions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  audit_log_id UUID NOT NULL REFERENCES public.audit_logs(id) ON DELETE RESTRICT,
  admin_user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
  admin_role VARCHAR(24) NOT NULL,
  target_user_id UUID REFERENCES public.users(id) ON DELETE RESTRICT,
  action_category VARCHAR(48) NOT NULL,
  action_code VARCHAR(64) NOT NULL,
  target_entity VARCHAR(48) NOT NULL,
  target_entity_id VARCHAR(128) NOT NULL,
  justification TEXT NOT NULL,
  ticket_reference VARCHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_admin_actions_audit_log UNIQUE (audit_log_id),
  CONSTRAINT chk_admin_actions_justification CHECK (length(btrim(justification)) >= 5)
);

CREATE INDEX idx_admin_actions_target_created
  ON public.admin_actions(target_user_id, created_at DESC);

CREATE TABLE public.notifications (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
  channel VARCHAR(24) NOT NULL,
  template_code VARCHAR(64) NOT NULL,
  idempotency_key VARCHAR(128) NOT NULL,
  recipient VARCHAR(255) NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  status VARCHAR(24) NOT NULL DEFAULT 'PENDING',
  attempt_count SMALLINT NOT NULL DEFAULT 0,
  sent_at TIMESTAMPTZ,
  last_error VARCHAR(255),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_notifications_idempotency UNIQUE (idempotency_key),
  CONSTRAINT chk_notifications_channel CHECK (channel IN ('EMAIL', 'TELEGRAM')),
  CONSTRAINT chk_notifications_status CHECK (status IN ('PENDING', 'SENT', 'FAILED', 'SKIPPED'))
);

CREATE INDEX idx_notifications_user_created ON public.notifications(user_id, created_at DESC);

CREATE TABLE public.agent_releases (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  version VARCHAR(32) NOT NULL,
  min_protocol_version SMALLINT NOT NULL DEFAULT 1,
  download_url VARCHAR(512) NOT NULL,
  sha256_checksum CHAR(64) NOT NULL,
  size_bytes BIGINT NOT NULL,
  ed25519_signature TEXT NOT NULL,
  release_notes TEXT NOT NULL,
  is_mandatory BOOLEAN NOT NULL DEFAULT FALSE,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  published_by_user_id UUID REFERENCES public.users(id) ON DELETE RESTRICT,
  published_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT uq_agent_releases_version UNIQUE (version),
  CONSTRAINT chk_agent_releases_size CHECK (size_bytes > 0)
);
