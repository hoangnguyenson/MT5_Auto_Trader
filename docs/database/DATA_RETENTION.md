# DATA RETENTION & PRIVACY IMPLEMENTATION (`DATA_RETENTION.md`)

- **Document ID**: `DB-IMPL-04`
- **Task**: `TASK 03 — Database Schema & Migrations`
- **Date**: `2026-12-11`

---

## 1. Enforced Schema-Level Data Protection & Retention Controls

| Domain / Table Group | PostgreSQL Delete / Mutation Rule | Retention Window | Implementation Mechanism |
|---|---|---|---|
| **Financial & Tax Records** (`orders`, `payment_transactions`, `invoices`, `payment_refunds`, `subscriptions`, `subscription_events`, `affiliate_credit_events`) | `ON DELETE RESTRICT`; `UPDATE`/`DELETE` revoked on event ledgers | **7 Years** hot / **10 Years** cold archive | Protected against cascade deletion even if a customer account is deactivated. |
| **Webhook Reconciliation** (`payment_webhook_events`) | `DELETE` revoked from `app_rw`; privileged RLS only | **2 Years** hot / **7 Years** archive | `trg_payment_webhook_events_redact` scrubs sensitive JSONB keys before storage. |
| **Tamper-Evident Security & Admin Audit** (`audit_logs`, `admin_actions`, `license_events`, `device_events`) | `UPDATE`/`DELETE` revoked + `trg_*_append_only` (`ERRCODE 55000`) | **3 Years** hot / **7 Years** archive | `trg_01_audit_logs_redact` scrubs secrets before `trg_02_audit_logs_hash_chain` computes SHA-256 `entry_hash`. |
| **Execution Jobs & Agent Events** (`execution_jobs`, `execution_job_events`, `agent_events`) | `ON DELETE RESTRICT`; `execution_job_events` append-only | **180 Days** (`90 Days` for `INFO` `agent_events`) | `trg_execution_jobs_guards` & `trg_agent_events_redact` scrub accidental credentials automatically. |
| **High-Frequency Heartbeats** (`agent_heartbeats`) | `ON DELETE CASCADE` on agent/device removal | **14 Days** rolling window | Indexed by `(agent_id, recorded_at DESC)` for bounded batch cleanup without table locks; latest liveness remains on `agents.last_heartbeat_at`. |
| **Ephemeral Auth & Session Hashes** (`user_sessions`, `device_sessions`, `auth_verification_tokens`, `desktop_auth_handoffs`) | `ON DELETE CASCADE` on user/device removal | **30 Days** past expiry/revocation | Only SHA-256 hashes (`CHAR(64)`) are stored — raw tokens never touch PostgreSQL. |
| **Customer Identity & MT5 Metadata** (`users`, `user_profiles`, `mt5_accounts`, `trading_configurations`) | Soft deactivation (`status = 'DEACTIVATED'`) + PII anonymization after **90-day** cooling-off | Account lifetime + **90 Days** | **Zero MT5 passwords** and **zero raw payment card data** exist anywhere in the schema. |

---

## 2. Known Limitations Deferred to Operational Tasks

1. Automated background cron sweepers for the 14-day `agent_heartbeats` window and 30-day expired token cleanup are scheduled as background worker tasks in `TASK 09 / TASK 12` (the supporting B-tree indexes and `ON DELETE` rules are already active in `0001_initial_foundation.sql`).
2. Encrypted cold-archive export to S3/Cloudflare R2 (`seq_no` range archival with signed checkpoint hash) is wired in `TASK 12` (`BACKUP_AND_RECOVERY.md`).
