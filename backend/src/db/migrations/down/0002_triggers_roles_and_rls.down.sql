-- ============================================================================
-- ROLLBACK 0002: DROP RLS POLICIES, TRIGGERS, AND HELPER FUNCTIONS
-- WARNING: Development / staging rollback only. Never drop audit guards in prod!
-- ============================================================================

DO $$
DECLARE
  pol RECORD;
BEGIN
  FOR pol IN
    SELECT schemaname, tablename, policyname
      FROM pg_policies
     WHERE schemaname = 'public'
  LOOP
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I;', pol.policyname, pol.schemaname, pol.tablename);
  END LOOP;
END
$$;

DO $$
DECLARE
  tbl RECORD;
BEGIN
  FOR tbl IN
    SELECT tablename
      FROM pg_tables
     WHERE schemaname = 'public'
       AND tablename <> 'schema_migrations'
  LOOP
    EXECUTE format('ALTER TABLE public.%I NO FORCE ROW LEVEL SECURITY;', tbl.tablename);
    EXECUTE format('ALTER TABLE public.%I DISABLE ROW LEVEL SECURITY;', tbl.tablename);
  END LOOP;
END
$$;

DROP TRIGGER IF EXISTS trg_01_audit_logs_redact ON public.audit_logs;
DROP TRIGGER IF EXISTS trg_02_audit_logs_hash_chain ON public.audit_logs;
DROP TRIGGER IF EXISTS trg_payment_webhook_events_redact ON public.payment_webhook_events;
DROP TRIGGER IF EXISTS trg_agent_events_redact ON public.agent_events;
DROP TRIGGER IF EXISTS trg_license_activations_max_devices ON public.license_activations;
DROP TRIGGER IF EXISTS trg_execution_jobs_guards ON public.execution_jobs;

DO $$
DECLARE
  t_name TEXT;
BEGIN
  FOREACH t_name IN ARRAY ARRAY[
    'audit_logs',
    'admin_actions',
    'subscription_events',
    'license_events',
    'device_events',
    'execution_job_events',
    'affiliate_credit_events'
  ]
  LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS trg_%I_append_only ON public.%I;', t_name, t_name);
  END LOOP;

  FOREACH t_name IN ARRAY ARRAY[
    'users',
    'user_profiles',
    'roles',
    'payment_providers',
    'plans',
    'plan_prices',
    'subscriptions',
    'orders',
    'payment_transactions',
    'payment_provider_customers',
    'entitlements',
    'licenses',
    'devices',
    'license_activations',
    'agents',
    'mt5_accounts',
    'trading_configurations'
  ]
  LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS trg_%I_touch_updated_at ON public.%I;', t_name, t_name);
  END LOOP;
END
$$;

GRANT USAGE ON SCHEMA public TO app_audit_definer, app_lookup_definer;

SET LOCAL ROLE app_lookup_definer;
DROP FUNCTION IF EXISTS public.fn_consume_desktop_handoff(CHAR, CHAR);
DROP FUNCTION IF EXISTS public.fn_complete_desktop_handoff(CHAR, UUID);
DROP FUNCTION IF EXISTS public.fn_create_desktop_handoff(UUID, CHAR, CHAR, VARCHAR, BOOLEAN, TIMESTAMPTZ);
DROP FUNCTION IF EXISTS public.fn_resolve_device_tenant(UUID, CHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_subscription_tenant_by_provider_ref(UUID, VARCHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_order_tenant(UUID, VARCHAR, VARCHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_referrer_by_code(VARCHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_device_session_by_refresh_hash(CHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_user_by_session_refresh_hash(CHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_user_by_verification_token(VARCHAR, CHAR);
DROP FUNCTION IF EXISTS public.fn_resolve_user_for_login(TEXT);
RESET ROLE;

SET LOCAL ROLE app_audit_definer;
DROP FUNCTION IF EXISTS public.fn_enforce_audit_log_hash_chain();
RESET ROLE;

DROP FUNCTION IF EXISTS public.fn_enforce_execution_job_guards();
DROP FUNCTION IF EXISTS public.fn_enforce_license_max_devices();
DROP FUNCTION IF EXISTS public.fn_redact_agent_event_jsonb();
DROP FUNCTION IF EXISTS public.fn_redact_webhook_jsonb();
DROP FUNCTION IF EXISTS public.fn_redact_audit_logs_jsonb();
DROP FUNCTION IF EXISTS public.fn_forbid_append_only_mutation();
DROP FUNCTION IF EXISTS public.fn_touch_updated_at();
DROP FUNCTION IF EXISTS public.fn_redact_sensitive_jsonb(JSONB);
DROP FUNCTION IF EXISTS public.fn_compute_audit_entry_hash(
  BIGINT, UUID, UUID, VARCHAR, UUID, VARCHAR, VARCHAR, VARCHAR, TEXT, JSONB, JSONB, JSONB, VARCHAR, VARCHAR, VARCHAR, TIMESTAMPTZ, CHAR
);
DROP FUNCTION IF EXISTS public.fn_compute_audit_entry_hash(
  BIGINT, UUID, UUID, VARCHAR, UUID, VARCHAR, VARCHAR, VARCHAR, TEXT, JSONB, JSONB, JSONB, VARCHAR, TIMESTAMPTZ, CHAR
);
DROP FUNCTION IF EXISTS public.app_is_privileged_context();
DROP FUNCTION IF EXISTS public.app_current_user_id();
