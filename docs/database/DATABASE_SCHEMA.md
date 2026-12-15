# DATABASE SCHEMA REFERENCE (`DATABASE_SCHEMA.md`)

- **Document ID**: `DB-IMPL-01`
- **Task**: `TASK 03 — Database Schema & Migrations` (Implemented & Tested on PostgreSQL 16.6)
- **Date**: `2026-12-11`
- **Engine**: **PostgreSQL 16.6** (`pgcrypto` enabled, native TCP via `pg.Pool`)
- **ORM & Migrations**: **Drizzle ORM** (`backend/src/db/schema/*.ts`) + **Versioned Raw PL/pgSQL Migrations** (`backend/src/db/migrations/0001_initial_foundation.sql`, `0002_triggers_roles_and_rls.sql`)

---

## 1. Multi-Tenant Role Separation & Defense-in-Depth RLS Architecture

All **41 canonical tables** in `public` have both `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` active (`relrowsecurity = true AND relforcerowsecurity = true`).

| PostgreSQL Role | Attributes | Purpose & Privilege Scope |
|---|---|---|
| `app_migrator` | `LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS` | Owns `public` schema, tables, indexes, and sequences. Used **exclusively** by `MIGRATION_DATABASE_URL` during schema deployment. |
| `app_login` | `LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS` | Used by runtime `DATABASE_URL` (`pg.Pool`). Holds **zero** direct table privileges (`42501 permission denied` if queried without `SET LOCAL ROLE app_rw`). |
| `app_rw` | `NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS` | Activated inside every `withTenantContext` / `withLookupBootstrapContext` / `withPrivilegedContext` transaction via `SET LOCAL ROLE app_rw` + transaction-local `app.current_user_id` and `app.current_role`. `UPDATE` and `DELETE` are revoked on all 7 append-only audit/ledger tables. |
| `app_audit_definer` | `NOLOGIN NOINHERIT NOSUPERUSER BYPASSRLS` | Holds `SELECT` **only** on `public.audit_logs` and owns `fn_enforce_audit_log_hash_chain()` (`SECURITY DEFINER SET search_path = pg_catalog, public`), serializing global `seq_no` and SHA-256 `entry_hash` across concurrent tenants via `pg_advisory_xact_lock(2026121101)` (`CRIT-01`). |
| `app_lookup_definer` | `NOLOGIN NOINHERIT NOSUPERUSER BYPASSRLS` | Holds minimal `SELECT` grants on `users`, `user_profiles`, `auth_verification_tokens`, `user_sessions`, `device_sessions`, `orders`, `subscriptions`, `devices` (plus `SELECT, INSERT, UPDATE` on `desktop_auth_handoffs`) to power 11 narrow UUID resolver functions (`HIGH-04`). Never returns password hashes, secrets, or cross-tenant payloads. |

---

## 2. Implemented 41-Table Inventory by Domain

### Domain A — Identity & Access (`9` Tables — `backend/src/db/schema/identity.ts`)
1. **`users`**: Tenant root (`UUIDv7` PK, normalized lowercase `email UNIQUE`, Argon2id `password_hash`, AES-256-GCM `totp_secret_enc BYTEA`, `entitlement_version`, lockout counters, `referred_by_user_id` with `chk_users_no_self_referral`).
2. **`user_profiles`**: 1:1 profile (`country_code`, `preferred_currency IN ('VND','USD')`, `referral_code UNIQUE`, `affiliate_extension_seconds_available BIGINT`, `affiliate_extension_seconds_pending BIGINT`, `risk_disclosure_accepted_at`).
3. **`roles`**: System RBAC catalog (`USER`, `ADMIN`, `SUPER_ADMIN`).
4. **`permissions`**: 24 module-scoped permissions (`idx_permissions_module`).
5. **`role_permissions`**: Composite PK `(role_id, permission_id)`.
6. **`user_roles`**: User-to-role grants (`UNIQUE(user_id, role_id)`). RLS permits tenant `SELECT` of own roles while restricting `INSERT/UPDATE/DELETE` strictly to privileged contexts (preventing self-escalation).
7. **`user_sessions`**: Refresh token family tracking (`token_family_id`, SHA-256 `refresh_token_hash UNIQUE`, IP/UA metadata, revocation fields).
8. **`auth_verification_tokens`**: Single-use SHA-256 hashed tokens (`EMAIL_VERIFICATION`, `PASSWORD_RESET`, `EMAIL_OTP`).
9. **`desktop_auth_handoffs`**: Short-lived desktop-to-browser PKCE/login handoffs (`handoff_code_hash UNIQUE`, `hwid_signal_hash`, `PENDING -> COMPLETED -> CONSUMED | EXPIRED`).

### Domain B — Subscription, Billing & 15% Affiliate Ledger (`12` Tables — `backend/src/db/schema/billing.ts`)
10. **`payment_providers`**: Provider capability registry (`STRIPE`, `PAYPAL`, `MOMO`, `VNPAY`, `SEPAY_VIETQR`, `SANDBOX_SIM`) with explicit `supports_native_recurring`, `supports_off_session_charge`, and refund flags.
11. **`plans`**: `FREE`, `BASIC`, `PRO` with integer `tier_value_weight SMALLINT CHECK (tier_value_weight > 0)` (`100`, `100`, `200`) for FX-free 15% affiliate time normalization.
12. **`plan_prices`**: 34 active `VND`/`USD` x `TRIAL`/`RECURRING`/`FIXED_DURATION` (`1, 3, 6, 12` months) SKUs stored strictly in `BIGINT` minor units (`uq_plan_prices_active_matrix`).
13. **`subscriptions`**: 8-state lifecycle (`PENDING`, `ACTIVE`, `PAST_DUE`, `CANCELLED`, `EXPIRED`, `SUSPENDED`, `REFUNDED`, `SUPERSEDED`), `superseded_by_subscription_id` self-composite FK, `uq_subscriptions_one_live_per_user`, `uq_subscriptions_provider_ref`, and `CHECK` constraints enforcing `FIXED_DURATION -> auto_renew_authorized = FALSE` and `RECURRING -> recurring_consent_at IS NOT NULL`.
14. **`orders`**: Supports `INITIAL_CHECKOUT`, `RECURRING_RENEWAL`, `PLAN_UPGRADE`, `BILLING_MODEL_SWITCH`; enforces `UNIQUE(user_id, idempotency_key)` and exact `BIGINT` arithmetic `total_amount_minor = subtotal_minor - discount_minor + tax_minor`.
15. **`payment_transactions`**: Provider-neutral settlement records (`UNIQUE(provider_code, provider_transaction_id)`, `UNIQUE(user_id, idempotency_key)`, composite tenant FKs to `orders` and `subscriptions`).
16. **`subscription_events`**: Append-only state transition ledger with composite tenant FKs to `subscriptions` and `payment_transactions`.
17. **`payment_webhook_events`**: Privileged-only idempotent webhook inbox (`UNIQUE(provider_code, provider_event_id)`) protected by recursive JSONB secret redaction.
18. **`payment_provider_customers`**: Maps `(user_id, payment_provider_id, currency)` to gateway customer/mandate IDs.
19. **`invoices`**: Immutable tax/billing snapshots (`UNIQUE(id, user_id)`, `UNIQUE(payment_transaction_id)`).
20. **`payment_refunds`**: Audited refund records (`UNIQUE(idempotency_key)`, `affiliate_seconds_clawed_back BIGINT`, composite tenant FKs to `payment_transactions` and `invoices`).
21. **`affiliate_credit_events`**: Append-only 15% non-withdrawable software usage time-extension ledger (`EARNED`, `REDEEMED`, `CLAWED_BACK`) with partial unique indexes `uq_aff_earned_tx` and `uq_aff_clawback_refund` and `CHECK(balance_after_base_seconds >= 0)`.

### Domain C — Entitlements (`3` Tables — `backend/src/db/schema/entitlements.ts`)
22. **`entitlement_features`**: 17 typed feature definitions (`BOOLEAN`, `INTEGER`, `DECIMAL`, `JSON_ARRAY`, `STRING`) aligned 1:1 with `ENTITLEMENT_ARCHITECTURE.md` and `config.py`.
23. **`entitlements`**: Normalized plan-to-feature matrix (`51` rows across `FREE`, `BASIC`, `PRO`).
24. **`subscription_entitlement_snapshots`**: Versioned per-tenant compiled entitlement snapshots (`UNIQUE(user_id, entitlement_version)`, `uq_entitlement_snapshot_current`).

### Domain D — License & Cryptographic Device Management (`6` Tables — `backend/src/db/schema/licensing.ts`)
25. **`licenses`**: Persistent per-user license (`uq_licenses_primary_per_user`, `max_devices`, `current_subscription_id` composite FK).
26. **`license_events`**: Append-only license lifecycle history.
27. **`devices`**: Ed25519 cryptographic device registry (`public_key_pem`, `public_key_fingerprint UNIQUE`, `hwid_signal_hash` advisory drift signal).
28. **`device_sessions`**: Revocable Agent refresh token families (`fk_device_sessions_device_tenant`).
29. **`license_activations`**: Active device-to-license bindings (`uq_license_activations_active_pair`) protected by `fn_enforce_license_max_devices()` (`SELECT ... FROM licenses FOR UPDATE`) to eliminate concurrent activation quota races.
30. **`device_events`**: Append-only device security audit events.

### Domain E — MT5 Agent & Trading Accounts (`5` Tables — `backend/src/db/schema/mt5_agents.ts`)
31. **`agents`**: Windows Customer-Side Execution Agent instances (`UNIQUE(device_id, agent_instance_key)`, `ON DELETE SET NULL (license_activation_id)`).
32. **`mt5_accounts`**: **Zero password columns** (`ADR-004`). Tracks `mt5_login`, `broker_name`, `broker_server`, `account_mode`, `PENDING_AGENT_PROOF -> ACTIVE` ownership status, `uq_mt5_accounts_active_login_server`, and PostgreSQL 16 column-targeted `ON DELETE SET NULL` on `(agent_id)`, `(device_id)`, and `(license_id)`.
33. **`trading_configurations`**: 1:1 per-MT5-account trading & safety limits (`max_lot_cap`, `max_open_trades`, `max_daily_dd_pct`, `kill_switch_scope`, `kill_switch_latched`).
34. **`agent_heartbeats`**: Time-series Agent & MT5 liveness telemetry (`idx_agent_heartbeats_agent_time`).
35. **`agent_events`**: Deduplicated Agent execution/risk events (`event_uuid UNIQUE`) with JSONB secret redaction.

### Domain F — Execution Jobs (`2` Tables — `backend/src/db/schema/jobs.ts`)
36. **`execution_jobs`**: 11-state remote control & execution command ledger (`CREATED`, `QUEUED`, `DELIVERED`, `ACKNOWLEDGED`, `VALIDATING`, `EXECUTING`, `SUCCEEDED`, `FAILED`, `UNKNOWN`, `CANCELLED`, `EXPIRED`) enforced by `fn_enforce_execution_job_guards()` (forbidding un-reconciled `UNKNOWN -> EXECUTING` retries and terminal state re-entry) + recursive JSONB secret redaction.
37. **`execution_job_events`**: Append-only job transition audit trail.

### Domain G — Audit, Administration, Notifications & Agent Releases (`4` Tables — `backend/src/db/schema/audit.ts`)
38. **`audit_logs`**: Append-only global SHA-256 hash-chained audit ledger (`trg_01_audit_logs_redact` -> `trg_02_audit_logs_hash_chain`).
39. **`admin_actions`**: Privileged-only administrative justification records (`length(btrim(justification)) >= 5`, 1:1 `audit_log_id`).
40. **`notifications`**: Idempotent `EMAIL`/`TELEGRAM` outbox (`UNIQUE(idempotency_key)`).
41. **`agent_releases`**: Ed25519-signed & SHA-256-checksummed Windows Agent release catalog.

---

## 3. Index Rationale

- **Hot Tenant Filtering**: Every high-cardinality tenant table indexes `(user_id, status)` or `(user_id, created_at DESC)` so RLS-filtered queries (`WHERE user_id = app_current_user_id()`) execute via single B-tree index range scans without heap sequential scans.
- **Agent Polling & Heartbeats**: `idx_execution_jobs_agent_status (agent_id, status, created_at)` allows O(log N) job retrieval for `QUEUED` jobs per Agent; `idx_agent_heartbeats_agent_time (agent_id, recorded_at DESC)` accelerates staleness monitoring and 14-day retention sweeps.
- **Partial Unique Indexes**: Enforce state-conditional business invariants directly inside PostgreSQL (`uq_subscriptions_one_live_per_user`, `uq_mt5_accounts_active_login_server`, `uq_license_activations_active_pair`, `uq_aff_earned_tx`, `uq_aff_clawback_refund`).
