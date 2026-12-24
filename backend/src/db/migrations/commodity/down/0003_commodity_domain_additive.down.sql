-- ============================================================================
-- DOWN MIGRATION 0003: DROP ALL 30 ADDITIVE COMMODITY TABLES (PRESERVES ALL 41 FX TABLES)
-- ============================================================================

DROP TABLE IF EXISTS public.commodity_ai_predictions CASCADE;
DROP TABLE IF EXISTS public.commodity_backtest_runs CASCADE;
DROP TABLE IF EXISTS public.commodity_execution_job_events CASCADE;
DROP TABLE IF EXISTS public.commodity_execution_jobs CASCADE;
DROP TABLE IF EXISTS public.commodity_idempotency_keys CASCADE;
DROP TABLE IF EXISTS public.commodity_execution_events CASCADE;
DROP TABLE IF EXISTS public.commodity_positions CASCADE;
DROP TABLE IF EXISTS public.commodity_fills CASCADE;
DROP TABLE IF EXISTS public.commodity_orders CASCADE;
DROP TABLE IF EXISTS public.commodity_signals CASCADE;
DROP TABLE IF EXISTS public.commodity_strategy_versions CASCADE;
DROP TABLE IF EXISTS public.commodity_strategies CASCADE;
DROP TABLE IF EXISTS public.commodity_risk_snapshots CASCADE;
DROP TABLE IF EXISTS public.commodity_risk_profiles CASCADE;
DROP TABLE IF EXISTS public.commodity_advisory_profiles CASCADE;
DROP TABLE IF EXISTS public.commodity_account_snapshots CASCADE;
DROP TABLE IF EXISTS public.commodity_agent_heartbeats CASCADE;
DROP TABLE IF EXISTS public.commodity_accounts CASCADE;
DROP TABLE IF EXISTS public.commodity_broker_connections CASCADE;
DROP TABLE IF EXISTS public.commodity_agents CASCADE;
DROP TABLE IF EXISTS public.commodity_agent_releases CASCADE;
DROP TABLE IF EXISTS public.commodity_model_evaluations CASCADE;
DROP TABLE IF EXISTS public.commodity_ai_models CASCADE;
DROP TABLE IF EXISTS public.commodity_market_events CASCADE;
DROP TABLE IF EXISTS public.commodity_market_bars CASCADE;
DROP TABLE IF EXISTS public.commodity_capital_tier_policies CASCADE;
DROP TABLE IF EXISTS public.commodity_trading_sessions CASCADE;
DROP TABLE IF EXISTS public.commodity_contract_specs CASCADE;
DROP TABLE IF EXISTS public.commodity_instruments CASCADE;
DROP TABLE IF EXISTS public.commodity_brokers CASCADE;
