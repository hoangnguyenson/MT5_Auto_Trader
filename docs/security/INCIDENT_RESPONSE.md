# Security & Financial Incident Response Playbook

## 1. Incident Severity Tiers & Response SLAs

- **SEV-1 (Critical — Immediate `< 15 min` response)**:
  - Suspected signing key compromise (`JWT_*`, `LEASE_*`, `TOTP_AES256_KEY_HEX`, or payment webhook secret).
  - Runaway automated trading loop or defective Agent release affecting live MT5 accounts.
  - Cross-tenant data exposure or `audit_logs` SHA-256 hash-chain tamper alert (`chainVerification.valid === false`).
- **SEV-2 (High — `< 1 hour` response)**:
  - Payment gateway webhook outage or spike in `QUARANTINED_MISMATCH` webhooks.
  - Credential stuffing / distributed brute-force attack against `/api/v1/auth/login`.
  - Suspected cloned customer Agent device (`CLONE_SUSPECTED_TOKEN_REUSE`).

---

## 2. Immediate Containment Procedures

### Scenario A — Runaway Strategy / Defective Agent Release (Trading Emergency)
1. **Halt New Automated Entries Platform-Wide**:
   - Authenticate as `ADMIN` or `SUPER_ADMIN` (with TOTP 2FA) and set `globalTradingEnabled = false` via `PUT /api/v1/admin/system/safety-limits` (with mandatory `justification`, or via Admin Console -> *Safety & Audit*).
   - Effect: Every connected Agent receives `canExecuteNewTrades: false` (`effectiveStatus: "GLOBAL_SAFETY_HALTED"`) on its next poll/lease validation while preserving customer manual control over open MT5 positions (`DRAIN_AND_PROTECT`).
2. **Quarantine Defective Agent Version**:
   - As `SUPER_ADMIN` (with TOTP 2FA), publish a patched release via `POST /api/v1/admin/releases` and bump `MIN_SUPPORTED_AGENT_VERSION` so older Agents receive `426` mandatory upgrade responses on `/api/v1/agent/poll`.

### Scenario B — Compromised Customer Account or Cloned Agent Device
1. **Automatic Trap**: If two machines replay a rotated device refresh token on `POST /api/v1/agent/token/refresh`, the backend automatically revokes the entire token family with `CLONE_SUSPECTED_TOKEN_REUSE`.
2. **Operator Containment**:
   - Revoke the customer's license & active devices (`POST /api/v1/admin/licenses/:id/revoke` with `justification`) or suspend the user (`POST /api/v1/admin/users/:id/suspend` with `justification`), which atomically revokes web & device sessions, sets `auto_trade_enabled = FALSE`, marks MT5 accounts `OFFLINE`, and cancels queued trading jobs.

### Scenario C — Payment Webhook Secret Leak or Fraudulent Settlement Attempt
1. Rotate the affected provider's webhook secret in the merchant dashboard and update `.env.production`, then restart the `api` container.
2. Inspect `payment_webhook_events` (`GET /api/v1/admin/webhooks?processingStatus=QUARANTINED_MISMATCH`) and `audit_logs` (`GET /api/v1/admin/audit-logs`) for anomalous `provider_event_id` entries.
3. For any unauthorized or refunded transaction, issue an audited refund/revocation (`POST /api/v1/admin/payments/:id/refund` or `POST /api/v1/admin/subscriptions/:id/adjust` with `action: "SUSPEND_SUBSCRIPTION"` and `justification`), automatically triggering two-stage affiliate time clawback.

### Scenario D — Ed25519 Signing Key Rotation
1. Generate fresh `JWT_*` and `LEASE_*` Ed25519 keypairs with incremented `JWT_KEY_ID` / `LEASE_KEY_ID`.
2. Deploy updated `.env.production`:
   - Existing `web-api` and `mt5-agent` access JWTs invalidate immediately, forcing clean re-authentication against intact `user_sessions` / `device_sessions`.
   - Windows Agents pull the new `leaseEd25519PublicKeyPem` via `GET /api/v1/releases/latest` and refresh their signed lease on `POST /api/v1/agent/poll`.

---

## 3. Forensics, Recovery & Post-Mortem

1. Export an immutable snapshot of the database (`pg_dump -Fc`) before destructive recovery steps.
2. Run `verifyAuditHashChain()` (`GET /api/v1/admin/audit-logs`) to verify ledger integrity and identify exact correlation `request_id` timelines.
3. Document root cause, blast radius, customer notifications, and regression tests added to `backend/tests/security_suite.test.ts` before closing the incident.
