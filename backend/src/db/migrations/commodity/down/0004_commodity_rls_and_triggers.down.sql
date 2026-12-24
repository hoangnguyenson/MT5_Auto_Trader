-- ============================================================================
-- DOWN MIGRATION 0004: DROP COMMODITY TRIGGERS, POLICIES & HELPER FUNCTIONS
-- ============================================================================

DROP TRIGGER IF EXISTS trg_commodity_execution_jobs_guards ON public.commodity_execution_jobs;
DROP TRIGGER IF EXISTS trg_commodity_orders_unknown_guard ON public.commodity_orders;
DROP TRIGGER IF EXISTS trg_commodity_exec_events_redact ON public.commodity_execution_events;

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
    IF to_regclass('public.' || t_name) IS NOT NULL THEN
      EXECUTE format('DROP TRIGGER IF EXISTS trg_%I_append_only ON public.%I;', t_name, t_name);
    END IF;
  END LOOP;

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
    IF to_regclass('public.' || t_name) IS NOT NULL THEN
      EXECUTE format('DROP TRIGGER IF EXISTS trg_%I_touch_updated_at ON public.%I;', t_name, t_name);
    END IF;
  END LOOP;
END
$$;

DROP FUNCTION IF EXISTS public.fn_trg_enforce_commodity_order_unknown_guard();
DROP FUNCTION IF EXISTS public.fn_trg_redact_commodity_exec_event();
DROP FUNCTION IF EXISTS public.fn_redact_commodity_jsonb(JSONB);
