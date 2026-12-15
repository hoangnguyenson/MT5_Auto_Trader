-- ============================================================================
-- ROLLBACK 0001: DROP ALL 41 APPLICATION TABLES IN REVERSE DEPENDENCY ORDER
-- WARNING: Development / test database reset only. NEVER run in production!
-- ============================================================================

DROP TABLE IF EXISTS public.agent_releases CASCADE;
DROP TABLE IF EXISTS public.notifications CASCADE;
DROP TABLE IF EXISTS public.admin_actions CASCADE;
DROP TABLE IF EXISTS public.audit_logs CASCADE;
DROP TABLE IF EXISTS public.execution_job_events CASCADE;
DROP TABLE IF EXISTS public.execution_jobs CASCADE;
DROP TABLE IF EXISTS public.agent_events CASCADE;
DROP TABLE IF EXISTS public.agent_heartbeats CASCADE;
DROP TABLE IF EXISTS public.trading_configurations CASCADE;
DROP TABLE IF EXISTS public.mt5_accounts CASCADE;
DROP TABLE IF EXISTS public.agents CASCADE;
DROP TABLE IF EXISTS public.device_events CASCADE;
DROP TABLE IF EXISTS public.license_activations CASCADE;
DROP TABLE IF EXISTS public.device_sessions CASCADE;
DROP TABLE IF EXISTS public.devices CASCADE;
DROP TABLE IF EXISTS public.license_events CASCADE;
DROP TABLE IF EXISTS public.licenses CASCADE;
DROP TABLE IF EXISTS public.subscription_entitlement_snapshots CASCADE;
DROP TABLE IF EXISTS public.entitlements CASCADE;
DROP TABLE IF EXISTS public.entitlement_features CASCADE;
DROP TABLE IF EXISTS public.affiliate_credit_events CASCADE;
DROP TABLE IF EXISTS public.payment_refunds CASCADE;
DROP TABLE IF EXISTS public.invoices CASCADE;
DROP TABLE IF EXISTS public.payment_provider_customers CASCADE;
DROP TABLE IF EXISTS public.payment_webhook_events CASCADE;
DROP TABLE IF EXISTS public.subscription_events CASCADE;
DROP TABLE IF EXISTS public.payment_transactions CASCADE;
DROP TABLE IF EXISTS public.orders CASCADE;
DROP TABLE IF EXISTS public.subscriptions CASCADE;
DROP TABLE IF EXISTS public.plan_prices CASCADE;
DROP TABLE IF EXISTS public.plans CASCADE;
DROP TABLE IF EXISTS public.payment_providers CASCADE;
DROP TABLE IF EXISTS public.desktop_auth_handoffs CASCADE;
DROP TABLE IF EXISTS public.auth_verification_tokens CASCADE;
DROP TABLE IF EXISTS public.user_sessions CASCADE;
DROP TABLE IF EXISTS public.user_roles CASCADE;
DROP TABLE IF EXISTS public.role_permissions CASCADE;
DROP TABLE IF EXISTS public.permissions CASCADE;
DROP TABLE IF EXISTS public.roles CASCADE;
DROP TABLE IF EXISTS public.user_profiles CASCADE;
DROP TABLE IF EXISTS public.users CASCADE;
