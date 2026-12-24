-- ============================================================================
-- MIGRATION 0004: COMMODITY DOMAIN 5-ROLE ACL, TRIGGERS & FORCE RLS (30 TABLES)
-- Engine: PostgreSQL 16+
-- Task: TASK 02 — Commodity Database Design & Additive Migrations
-- ============================================================================

-- 1. LEAST-PRIVILEGE GRANTS & APPEND-ONLY LEDGER HARDENING
DO $$
DECLARE
  t_name TEXT;
  v_tables TEXT[] := ARRAY[
    'commodity_brokers',
    'commodity_instruments',
    'commodity_contract_specs',
    'commodity_trading_sessions',
    'commodity_capital_tier_policies',
    'commodity_market_bars',
    'commodity_market_events',
    'commodity_ai_models',
    'commodity_model_evaluations',
    'commodity_agent_releases',
    'commodity_agents',
    'commodity_agent_heartbeats',
    'commodity_broker_connections',
    'commodity_accounts',
    'commodity_account_snapshots',
    'commodity_advisory_profiles',
    'commodity_risk_profiles',
    'commodity_risk_snapshots',
    'commodity_strategies',
    'commodity_strategy_versions',
    'commodity_signals',
    'commodity_orders',
    'commodity_fills',
    'commodity_positions',
    'commodity_execution_events',
    'commodity_idempotency_keys',
    'commodity_execution_jobs',
    'commodity_execution_job_events',
    'commodity_backtest_runs',
    'commodity_ai_predictions'
  ];
BEGIN
  FOREACH t_name IN ARRAY v_tables
  LOOP
    EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, app_login;', t_name);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO app_rw;', t_name);
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', t_name);
    EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', t_name);
  END LOOP;
END
$$;

REVOKE UPDATE, DELETE ON TABLE
  public.commodity_fills,
  public.commodity_execution_events,
  public.commodity_execution_job_events
FROM app_rw;

-- 2. COMMODITY JSONB SECRET REDACTION & ORDER / JOB LIFECYCLE TRIGGERS

CREATE OR REPLACE FUNCTION public.fn_redact_commodity_jsonb(p_data JSONB)
RETURNS JSONB
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
  v_type TEXT;
  v_key TEXT;
  v_val JSONB;
  v_out JSONB;
  v_elem JSONB;
BEGIN
  IF p_data IS NULL THEN
    RETURN NULL;
  END IF;

  v_type := jsonb_typeof(p_data);
  IF v_type = 'object' THEN
    v_out := '{}'::jsonb;
    FOR v_key, v_val IN SELECT * FROM jsonb_each(p_data)
    LOOP
      IF lower(v_key) ~ '(password|passwd|pwd|secret|private_key|totp|access_token|refresh_token|api_key|member_token|cqg_token|session_secret|authorization|cookie)' THEN
        v_out := v_out || jsonb_build_object(v_key, '[REDACTED_BY_DB_GUARD]');
      ELSE
        v_out := v_out || jsonb_build_object(v_key, public.fn_redact_commodity_jsonb(v_val));
      END IF;
    END LOOP;
    RETURN v_out;
  ELSIF v_type = 'array' THEN
    v_out := '[]'::jsonb;
    FOR v_elem IN SELECT * FROM jsonb_array_elements(p_data)
    LOOP
      v_out := v_out || jsonb_build_array(public.fn_redact_commodity_jsonb(v_elem));
    END LOOP;
    RETURN v_out;
  ELSE
    RETURN p_data;
  END IF;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_trg_redact_commodity_exec_event()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.payload_redacted := COALESCE(public.fn_redact_commodity_jsonb(NEW.payload_redacted), '{}'::jsonb);
  RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.fn_trg_enforce_commodity_order_unknown_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.status = 'UNKNOWN' THEN
    NEW.reconciliation_required := TRUE;
  ELSIF TG_OP = 'UPDATE' AND OLD.status = 'UNKNOWN' AND NEW.status IN ('ACKNOWLEDGED', 'PARTIALLY_FILLED', 'FILLED', 'REJECTED', 'CANCELLED', 'EXPIRED') THEN
    NEW.reconciliation_required := FALSE;
  END IF;
  RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.fn_redact_commodity_jsonb(JSONB) FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_trg_redact_commodity_exec_event() FROM PUBLIC, app_login;
REVOKE ALL ON FUNCTION public.fn_trg_enforce_commodity_order_unknown_guard() FROM PUBLIC, app_login;

GRANT EXECUTE ON FUNCTION public.fn_redact_commodity_jsonb(JSONB) TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_trg_redact_commodity_exec_event() TO app_rw;
GRANT EXECUTE ON FUNCTION public.fn_trg_enforce_commodity_order_unknown_guard() TO app_rw;

-- Attach updated_at touch triggers
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'commodity_brokers',
    'commodity_instruments',
    'commodity_capital_tier_policies',
    'commodity_ai_models',
    'commodity_agents',
    'commodity_broker_connections',
    'commodity_accounts',
    'commodity_advisory_profiles',
    'commodity_risk_profiles',
    'commodity_strategies',
    'commodity_orders',
    'commodity_positions'
  ]
  LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%I_touch_updated_at BEFORE UPDATE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.fn_touch_updated_at();',
      t_name,
      t_name
    );
  END LOOP;
END
$$;

-- Attach append-only immutability triggers
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'commodity_fills',
    'commodity_execution_events',
    'commodity_execution_job_events'
  ]
  LOOP
    EXECUTE format(
      'CREATE TRIGGER trg_%I_append_only BEFORE UPDATE OR DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.fn_forbid_append_only_mutation();',
      t_name,
      t_name
    );
  END LOOP;
END
$$;

CREATE TRIGGER trg_commodity_exec_events_redact
  BEFORE INSERT OR UPDATE ON public.commodity_execution_events
  FOR EACH ROW EXECUTE FUNCTION public.fn_trg_redact_commodity_exec_event();

CREATE TRIGGER trg_commodity_orders_unknown_guard
  BEFORE INSERT OR UPDATE ON public.commodity_orders
  FOR EACH ROW EXECUTE FUNCTION public.fn_trg_enforce_commodity_order_unknown_guard();

CREATE TRIGGER trg_commodity_execution_jobs_guards
  BEFORE INSERT OR UPDATE ON public.commodity_execution_jobs
  FOR EACH ROW EXECUTE FUNCTION public.fn_enforce_execution_job_guards();

-- 3. FORCE ROW LEVEL SECURITY POLICIES ON ALL 30 COMMODITY TABLES

-- 3.1 Global Read-Catalog / Admin-Write Tables (9 tables)
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'commodity_brokers',
    'commodity_instruments',
    'commodity_contract_specs',
    'commodity_trading_sessions',
    'commodity_capital_tier_policies',
    'commodity_market_events',
    'commodity_ai_models',
    'commodity_model_evaluations',
    'commodity_agent_releases'
  ]
  LOOP
    EXECUTE format(
      'CREATE POLICY pol_%I_select ON public.%I FOR SELECT TO app_rw USING (TRUE);',
      t_name, t_name
    );
    EXECUTE format(
      'CREATE POLICY pol_%I_write ON public.%I FOR ALL TO app_rw USING (public.app_is_privileged_context()) WITH CHECK (public.app_is_privileged_context());',
      t_name, t_name
    );
  END LOOP;
END
$$;

-- 3.2 Market Data Bars (Strict Redistribution Isolation: TENANT_PRIVATE vs LICENSED_PLATFORM_PUBLIC)
CREATE POLICY pol_commodity_market_bars_select ON public.commodity_market_bars
  FOR SELECT TO app_rw
  USING (
    (redistribution_scope = 'TENANT_PRIVATE' AND owner_user_id = public.app_current_user_id())
    OR redistribution_scope = 'LICENSED_PLATFORM_PUBLIC'
    OR public.app_is_privileged_context()
  );

CREATE POLICY pol_commodity_market_bars_insert ON public.commodity_market_bars
  FOR INSERT TO app_rw
  WITH CHECK (
    (redistribution_scope = 'TENANT_PRIVATE' AND owner_user_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  );

CREATE POLICY pol_commodity_market_bars_update ON public.commodity_market_bars
  FOR UPDATE TO app_rw
  USING (
    (redistribution_scope = 'TENANT_PRIVATE' AND owner_user_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  )
  WITH CHECK (
    (redistribution_scope = 'TENANT_PRIVATE' AND owner_user_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  );

CREATE POLICY pol_commodity_market_bars_delete ON public.commodity_market_bars
  FOR DELETE TO app_rw
  USING (
    (redistribution_scope = 'TENANT_PRIVATE' AND owner_user_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  );

-- 3.3 Strategies & Strategy Versions (System baseline `owner_id IS NULL` readable by all; custom strategies tenant-scoped)
CREATE POLICY pol_commodity_strategies_select ON public.commodity_strategies
  FOR SELECT TO app_rw
  USING (owner_id IS NULL OR owner_id = public.app_current_user_id() OR public.app_is_privileged_context());

CREATE POLICY pol_commodity_strategies_write ON public.commodity_strategies
  FOR ALL TO app_rw
  USING (owner_id = public.app_current_user_id() OR public.app_is_privileged_context())
  WITH CHECK (
    (owner_id IS NOT NULL AND owner_id = public.app_current_user_id())
    OR public.app_is_privileged_context()
  );

CREATE POLICY pol_commodity_strategy_versions_select ON public.commodity_strategy_versions
  FOR SELECT TO app_rw
  USING (
    EXISTS (
      SELECT 1 FROM public.commodity_strategies s
       WHERE s.id = commodity_strategy_versions.strategy_id
         AND (s.owner_id IS NULL OR s.owner_id = public.app_current_user_id() OR public.app_is_privileged_context())
    )
  );

CREATE POLICY pol_commodity_strategy_versions_write ON public.commodity_strategy_versions
  FOR ALL TO app_rw
  USING (
    public.app_is_privileged_context()
    OR EXISTS (
      SELECT 1 FROM public.commodity_strategies s
       WHERE s.id = commodity_strategy_versions.strategy_id
         AND s.owner_id = public.app_current_user_id()
    )
  )
  WITH CHECK (
    public.app_is_privileged_context()
    OR EXISTS (
      SELECT 1 FROM public.commodity_strategies s
       WHERE s.id = commodity_strategy_versions.strategy_id
         AND s.owner_id = public.app_current_user_id()
    )
  );

-- 3.4 Strict `user_id` Tenant-Isolated Tables (18 tables)
DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'commodity_agents',
    'commodity_agent_heartbeats',
    'commodity_broker_connections',
    'commodity_accounts',
    'commodity_account_snapshots',
    'commodity_advisory_profiles',
    'commodity_risk_profiles',
    'commodity_risk_snapshots',
    'commodity_signals',
    'commodity_orders',
    'commodity_fills',
    'commodity_positions',
    'commodity_execution_events',
    'commodity_idempotency_keys',
    'commodity_execution_jobs',
    'commodity_execution_job_events',
    'commodity_backtest_runs',
    'commodity_ai_predictions'
  ]
  LOOP
    EXECUTE format(
      'CREATE POLICY pol_%I_tenant_isolation ON public.%I FOR ALL TO app_rw USING (user_id = public.app_current_user_id() OR public.app_is_privileged_context()) WITH CHECK (user_id = public.app_current_user_id() OR public.app_is_privileged_context());',
      t_name, t_name
    );
  END LOOP;
END
$$;
