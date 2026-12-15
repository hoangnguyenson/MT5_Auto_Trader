# ENTITY RELATIONSHIP DIAGRAM (`ENTITY_RELATIONSHIP.md`)

- **Document ID**: `DB-ARCH-02`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — 41-Table Canonical Graph)
- **Date**: `2026-12-11`

---

## 1. Core Multi-Tenant Entity Relationship Diagram (`41` Tables)

```mermaid
erDiagram
    USERS ||--|| USER_PROFILES : "has profile & base-weight time balance"
    USERS ||--o{ AFFILIATE_CREDIT_EVENTS : "earns / redeems / claws back 15%"
    USERS ||--o{ USER_ROLES : "assigned"
    ROLES ||--o{ USER_ROLES : "grants"
    ROLES ||--o{ ROLE_PERMISSIONS : "contains"
    PERMISSIONS ||--o{ ROLE_PERMISSIONS : "included in"
    USERS ||--o{ USER_SESSIONS : "rotates refresh families"
    USERS ||--o{ AUTH_VERIFICATION_TOKENS : "verifies email/reset"
    USERS ||--o{ DESKTOP_AUTH_HANDOFFS : "completes browser handoff"

    PLANS ||--o{ PLAN_PRICES : "priced per VND/USD & model"
    PLANS ||--o{ ENTITLEMENTS : "defines quotas"
    ENTITLEMENT_FEATURES ||--o{ ENTITLEMENTS : "typed feature"

    USERS ||--o{ SUBSCRIPTIONS : "owns (max 1 ACTIVE/PAST_DUE)"
    PLANS ||--o{ SUBSCRIPTIONS : "subscribes to (tier_value_weight)"
    SUBSCRIPTIONS ||--o{ SUBSCRIPTION_EVENTS : "logs transitions"
    SUBSCRIPTIONS |o--o| SUBSCRIPTIONS : "superseded_by_subscription_id"
    USERS ||--o{ SUBSCRIPTION_ENTITLEMENT_SNAPSHOTS : "compiled v1..vN"

    USERS ||--o{ ORDERS : "checkout or RECURRING_RENEWAL"
    ORDERS ||--o{ PAYMENT_TRANSACTIONS : "settled by"
    PAYMENT_PROVIDERS ||--o{ PAYMENT_TRANSACTIONS : "processed via"
    PAYMENT_PROVIDERS ||--o{ PAYMENT_WEBHOOK_EVENTS : "delivers idempotent"
    PAYMENT_TRANSACTIONS ||--o| INVOICES : "generates"
    PAYMENT_TRANSACTIONS ||--o{ PAYMENT_REFUNDS : "refunded by"
    PAYMENT_TRANSACTIONS ||--o{ AFFILIATE_CREDIT_EVENTS : "credits referrer"
    PAYMENT_REFUNDS ||--o{ AFFILIATE_CREDIT_EVENTS : "claws back"

    USERS ||--o{ LICENSES : "holds persistent tenant license"
    SUBSCRIPTIONS |o--o{ LICENSES : "current_subscription_id"
    LICENSES ||--o{ LICENSE_EVENTS : "records renewals & upgrades"
    USERS ||--o{ DEVICES : "registers Ed25519 key"
    DEVICES ||--o{ DEVICE_SESSIONS : "authenticates polls"
    LICENSES ||--o{ LICENSE_ACTIVATIONS : "activates (<= max_devices)"
    DEVICES ||--o{ LICENSE_ACTIVATIONS : "bound to"
    DEVICES ||--o{ DEVICE_EVENTS : "audits lifecycle"

    DEVICES ||--o{ AGENTS : "runs Windows Agent"
    USERS ||--o{ MT5_ACCOUNTS : "PENDING_AGENT_PROOF -> ACTIVE"
    AGENTS |o--o{ MT5_ACCOUNTS : "SET NULL (agent_id)"
    MT5_ACCOUNTS ||--|| TRADING_CONFIGURATIONS : "configured by"
    AGENTS ||--o{ AGENT_HEARTBEATS : "emits liveness"
    AGENTS ||--o{ AGENT_EVENTS : "reports trade events"

    AGENTS ||--o{ EXECUTION_JOBS : "executes 11-state FSM"
    MT5_ACCOUNTS ||--o{ EXECUTION_JOBS : "targets account"
    EXECUTION_JOBS ||--o{ EXECUTION_JOB_EVENTS : "records transitions"

    AUDIT_LOGS ||--o| ADMIN_ACTIONS : "justifies admin op"
    USERS ||--o{ NOTIFICATIONS : "receives emails"
```

---

## 2. Verified Graph Integrity Rules

1. **100% Composite Same-Tenant Foreign Keys (`HIGH-01` Verified)**: Every child-to-parent tenant reference uses `(ref_id, user_id) -> parent(id, user_id)`, and every nullable sibling reference (`mt5_accounts.agent_id`, `mt5_accounts.device_id`, `mt5_accounts.license_id`, `agents.license_activation_id`, `agent_heartbeats.mt5_account_id`, `agent_events.mt5_account_id`) uses PostgreSQL 16 column-targeted `ON DELETE SET NULL (<nullable_col>)`.
2. **Subscription Supersession & License Continuity (`HIGH-03`)**: Replacing an active subscription transitions `old_sub -> SUPERSEDED` (`superseded_by_subscription_id = new_sub.id`) before activating `new_sub`, updating `licenses.current_subscription_id` seamlessly.
3. **Lock-Ordered Cross-Tenant Audit Chain (`CRIT-01`)**: `audit_logs.seq_no` is assigned inside `app_audit_definer`'s `SECURITY DEFINER` `BEFORE INSERT` trigger strictly after `pg_advisory_xact_lock(2026121101)`.
