# ENTITY RELATIONSHIPS (`ENTITY_RELATIONSHIPS.md`)

- **Document ID**: `DB-IMPL-02`
- **Task**: `TASK 03 — Database Schema & Migrations` (41-Table Implemented Schema)
- **Date**: `2026-12-11`

---

## 1. Complete 41-Table Multi-Tenant Entity Relationship Diagram

```mermaid
erDiagram
    USERS ||--|| USER_PROFILES : "1:1 profile & base-weight affiliate balance"
    USERS ||--o{ AFFILIATE_CREDIT_EVENTS : "earns / redeems / claws back 15%"
    USERS ||--o{ USER_ROLES : "assigned"
    ROLES ||--o{ USER_ROLES : "grants"
    ROLES ||--o{ ROLE_PERMISSIONS : "contains"
    PERMISSIONS ||--o{ ROLE_PERMISSIONS : "included in"
    USERS ||--o{ USER_SESSIONS : "rotates refresh families"
    USERS ||--o{ AUTH_VERIFICATION_TOKENS : "verifies email/reset/OTP"
    USERS ||--o{ DESKTOP_AUTH_HANDOFFS : "completes desktop login"

    PLANS ||--o{ PLAN_PRICES : "VND & USD minor-unit SKUs"
    PLANS ||--o{ ENTITLEMENTS : "defines plan quotas"
    ENTITLEMENT_FEATURES ||--o{ ENTITLEMENTS : "14 typed features"

    USERS ||--o{ SUBSCRIPTIONS : "owns (<=1 ACTIVE/PAST_DUE)"
    PLANS ||--o{ SUBSCRIPTIONS : "tier_value_weight"
    SUBSCRIPTIONS ||--o{ SUBSCRIPTION_EVENTS : "append-only transitions"
    SUBSCRIPTIONS |o--o| SUBSCRIPTIONS : "superseded_by_subscription_id"
    USERS ||--o{ SUBSCRIPTION_ENTITLEMENT_SNAPSHOTS : "versioned snapshots"

    USERS ||--o{ ORDERS : "checkout / renewal / upgrade"
    ORDERS ||--o{ PAYMENT_TRANSACTIONS : "settled by"
    PAYMENT_PROVIDERS ||--o{ PAYMENT_TRANSACTIONS : "adapter gateway"
    PAYMENT_PROVIDERS ||--o{ PAYMENT_WEBHOOK_EVENTS : "idempotent webhooks"
    USERS ||--o{ PAYMENT_PROVIDER_CUSTOMERS : "gateway customer refs"
    PAYMENT_TRANSACTIONS ||--o| INVOICES : "1:1 invoice snapshot"
    PAYMENT_TRANSACTIONS ||--o{ PAYMENT_REFUNDS : "refunded by"
    PAYMENT_TRANSACTIONS ||--o{ AFFILIATE_CREDIT_EVENTS : "EARNED (15%)"
    PAYMENT_REFUNDS ||--o{ AFFILIATE_CREDIT_EVENTS : "CLAWED_BACK"

    USERS ||--o{ LICENSES : "primary persistent license"
    SUBSCRIPTIONS |o--o{ LICENSES : "current_subscription_id"
    LICENSES ||--o{ LICENSE_EVENTS : "append-only events"
    USERS ||--o{ DEVICES : "Ed25519 device identity"
    DEVICES ||--o{ DEVICE_SESSIONS : "agent refresh tokens"
    LICENSES ||--o{ LICENSE_ACTIVATIONS : "FOR UPDATE max_devices guard"
    DEVICES ||--o{ LICENSE_ACTIVATIONS : "activated device"
    DEVICES ||--o{ DEVICE_EVENTS : "append-only device audit"

    DEVICES ||--o{ AGENTS : "Windows Execution Agent"
    LICENSE_ACTIVATIONS |o--o{ AGENTS : "SET NULL (license_activation_id)"
    USERS ||--o{ MT5_ACCOUNTS : "zero-password metadata"
    AGENTS |o--o{ MT5_ACCOUNTS : "SET NULL (agent_id)"
    DEVICES |o--o{ MT5_ACCOUNTS : "SET NULL (device_id)"
    LICENSES |o--o{ MT5_ACCOUNTS : "SET NULL (license_id)"
    MT5_ACCOUNTS ||--|| TRADING_CONFIGURATIONS : "1:1 safety & strategy config"
    AGENTS ||--o{ AGENT_HEARTBEATS : "14-day liveness telemetry"
    AGENTS ||--o{ AGENT_EVENTS : "redacted trade/risk events"

    AGENTS ||--o{ EXECUTION_JOBS : "11-state FSM"
    MT5_ACCOUNTS ||--o{ EXECUTION_JOBS : "target MT5 login"
    EXECUTION_JOBS ||--o{ EXECUTION_JOB_EVENTS : "append-only job audit"

    AUDIT_LOGS ||--o| ADMIN_ACTIONS : "mandatory justification"
    USERS ||--o{ NOTIFICATIONS : "idempotent email/telegram"
    USERS ||--o{ AGENT_RELEASES : "publishes signed binaries"
```

---

## 2. Referential & Tenant Ownership Guarantees

1. **Composite Same-Tenant Foreign Keys (`(ref_id, user_id)`)**: All parent tenant entities (`subscriptions`, `orders`, `payment_transactions`, `invoices`, `licenses`, `devices`, `license_activations`, `agents`, `mt5_accounts`, `execution_jobs`) expose `UNIQUE (id, user_id)` and all child tenant tables reference `(parent_id, user_id)` so cross-tenant foreign key wiring fails immediately with PostgreSQL `23503`.
2. **PostgreSQL 16 Column-Targeted `ON DELETE SET NULL (<nullable_col>)`**: Applied to `agents.license_activation_id`, `mt5_accounts.{agent_id, device_id, license_id}`, `agent_heartbeats.mt5_account_id`, and `agent_events.mt5_account_id` so optional sibling cleanup never violates `user_id NOT NULL`.
3. **Financial & Audit Preservation (`ON DELETE RESTRICT` + Revoked `UPDATE`/`DELETE`)**: Deleting a `users` record that owns financial, license, or execution history is blocked by `ON DELETE RESTRICT`; append-only event/audit tables forbid mutation at both PostgreSQL ACL and trigger levels.
