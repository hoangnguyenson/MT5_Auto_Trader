# DATA RETENTION, DELETION & PRIVACY POLICY (`DATA_RETENTION_POLICY.md`)

- **Document ID**: `DB-ARCH-03`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Retention Schedule by Entity Classification

| Data Category | Tables | Hot PostgreSQL Retention | Cold Archive (Encrypted R2/S3) | Purging / Deletion Mechanism |
|---|---|---|---|---|
| **Financial, Tax & Billing Ledgers** | `orders`, `payment_transactions`, `invoices`, `payment_refunds`, `subscriptions`, `subscription_events` | **7 Years** (Statutory accounting & tax compliance) | **10 Years** | `ON DELETE RESTRICT`; never hard-deleted during retention window. |
| **Webhook Reconciliation Records** | `payment_webhook_events` | **2 Years** | **7 Years** | Redacted payloads only (no card PAN/CVV or secrets ever stored). |
| **Security & Administrative Audit Trail** | `audit_logs`, `admin_actions`, `license_events`, `device_events` | **3 Years** | **7 Years** | Append-only (`UPDATE`/`DELETE` revoked); archived by contiguous `seq_no` range with signed checkpoint hash. |
| **Trading Execution Jobs & Events** | `execution_jobs`, `execution_job_events`, `agent_events` | **180 Days** (`90 Days` for `INFO` `agent_events`) | **2 Years** | Scheduled worker batch-archives terminal rows older than cutoff. |
| **High-Frequency Liveness Telemetry** | `agent_heartbeats` | **14 Days** (`agents.last_heartbeat_at` always retains latest) | Not archived (ephemeral telemetry) | Daily background sweeper deletes `recorded_at < NOW() - INTERVAL '14 days'` in bounded batches. |
| **Ephemeral Auth & Session Tokens** | `user_sessions`, `device_sessions`, `auth_verification_tokens`, `desktop_auth_handoffs` | **30 Days** past `expires_at` / `revoked_at` | None | Daily cleanup job purges expired/consumed token hashes (`>30d` old). |
| **Customer Account & Profile PII** | `users`, `user_profiles`, `mt5_accounts` | Active account lifetime + **90 Days** cooling-off | Anonymized Tombstone | Account deletion request revokes all sessions/devices/agents, anonymizes `email` (`deleted_<uuid>@redacted.invalid`), `full_name`, `telegram_chat_id`, and unbinds `mt5_accounts` while preserving non-PII financial invoice ledger integrity. |

---

## 2. Data Minimization Rules

1. **Zero MT5 Password Storage**: Neither `mt5_accounts` nor any JSONB column may ever store MT5 master or investor passwords.
2. **Zero Payment Card Storage**: Payment card numbers, CVVs, bank login credentials, and raw e-wallet tokens never touch our servers (handled exclusively on hosted gateway pages).
3. **Minimal Trading Data**: Cloud stores only current account health metrics (`latest_balance`, `latest_equity`, `daily_dd_pct`, `open_bot_positions`) and bot execution job events — never full tick histories or unnecessary personal broker statements.
