export * from './utils.ts';
export * from './identity.ts';
export * from './billing.ts';
export * from './entitlements.ts';
export * from './licensing.ts';
export * from './mt5_agents.ts';
export * from './jobs.ts';
export * from './audit.ts';
export * from './commodity.ts';

export const CANONICAL_41_TABLES = [
  // Domain A — Identity & Access (9)
  'users',
  'user_profiles',
  'roles',
  'permissions',
  'role_permissions',
  'user_roles',
  'user_sessions',
  'auth_verification_tokens',
  'desktop_auth_handoffs',
  // Domain B — Subscription, Billing & Affiliate Ledger (12)
  'payment_providers',
  'plans',
  'plan_prices',
  'subscriptions',
  'orders',
  'payment_transactions',
  'subscription_events',
  'payment_webhook_events',
  'payment_provider_customers',
  'invoices',
  'payment_refunds',
  'affiliate_credit_events',
  // Domain C — Entitlements (3)
  'entitlement_features',
  'entitlements',
  'subscription_entitlement_snapshots',
  // Domain D — License & Cryptographic Device Management (6)
  'licenses',
  'license_events',
  'devices',
  'device_sessions',
  'license_activations',
  'device_events',
  // Domain E — MT5 Agent & Trading Accounts (5)
  'agents',
  'mt5_accounts',
  'trading_configurations',
  'agent_heartbeats',
  'agent_events',
  // Domain F — Execution Jobs (2)
  'execution_jobs',
  'execution_job_events',
  // Domain G — Audit, Administration, Notifications & Agent Releases (4)
  'audit_logs',
  'admin_actions',
  'notifications',
  'agent_releases',
] as const;
