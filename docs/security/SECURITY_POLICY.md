# Security Policy — AURA FX / APEX SNIPER SaaS

## 1. Core Security Principles

AURA FX / APEX SNIPER is a commercial financial trading automation platform. Security, customer account isolation, trading execution safety, and financial ledger integrity take strict precedence over development convenience:

1. **Zero Cloud Custody of MT5 Trading Passwords**:
   - Customer MT5 credentials stay exclusively inside the customer's local official MetaTrader 5 terminal on their Windows PC or Windows VPS.
   - The SaaS database (`mt5_accounts`) has **zero password columns**, all API endpoints reject password fields (`400 MT5_PASSWORD_UPLOAD_FORBIDDEN`), and PostgreSQL PL/pgSQL JSONB redaction triggers scrub sensitive keys (`[REDACTED_BY_DB_GUARD]`).
2. **Backend-Enforced Multi-Tenant Isolation**:
   - Frontend state, subscription badges, and pricing parameters are never trusted.
   - Every tenant query executes as non-superuser `app_login -> SET LOCAL ROLE app_rw` with `SET LOCAL app.current_user_id` under PostgreSQL 16 **`ENABLE + FORCE ROW LEVEL SECURITY`** across all `41` canonical tables.
3. **Cryptographic Key & Audience Separation**:
   - Separate **Ed25519** keypairs for Access JWTs (`JWT_*`) versus Offline-Verifiable Entitlement Leases (`LEASE_*`).
   - Strict JWT `aud` enforcement (`web-api` vs `mt5-agent`) prevents cross-channel token confusion.
   - User passwords hashed exclusively with **Argon2id** (`64 MiB` memory, `t=3` iterations, `p=1`).
   - User TOTP 2FA secrets encrypted with **AES-256-GCM** envelope encryption (`TOTP_AES256_KEY_HEX` held outside the database).
4. **3-Layer Customer Agent Authentication & Replay Defense**:
   - Device Ed25519 private keys protected at rest via Windows **DPAPI (`CryptProtectData` CurrentUser)**.
   - Every `/api/v1/agent/*` call verifies Bearer `mt5-agent` JWT + **`±60,000 ms` (`±60s`)** timestamp window + single-use `(deviceId, nonce)` (`agent_request_nonces`, `180s` TTL) + Ed25519 signature over the 6-line canonical payload:
     `METHOD\nPATH_WITH_QUERY\nX-Device-Id\nX-Timestamp\nX-Nonce\nSHA256_HEX(RAW_BODY)`.
5. **Fail-Closed Payment Webhooks & Immutable Audit Trail**:
   - Subscriptions never activate from frontend success redirects—only from cryptographically verified, idempotent payment webhooks or TOTP-authenticated Admin grants.
   - All security, financial, and administrative mutations record SHA-256 hash-chained entries in `audit_logs` (`UPDATE` and `DELETE` revoked at the PostgreSQL role level).

---

## 2. Vulnerability Classification & Release Gate

| Severity | Definition | Release Policy |
|---|---|---|
| `CRITICAL` | Cross-tenant data breach, auth/RBAC bypass, arbitrary webhook spoofing, MT5 credential exposure, duplicate live trade execution. | **Immediate Release Blocker** (`0` allowed). |
| `HIGH` | CSRF bypass on state mutations, privilege escalation (`USER -> ADMIN`), missing rate-limit/lockout on auth, unverified binary update URL, disaster-recovery ACL corruption. | **Immediate Release Blocker** (`0` allowed). |
| `MEDIUM` | Verbose internal error disclosure, missing defense-in-depth header, non-exploitable race condition handled by DB constraint. | Remediate prior to launch or document compensating control. |
| `LOW` / `INFORMATIONAL` | Minor UX/hardening improvements with no security boundary impact. | Tracked in backlog. |

---

## 3. Secret Handling & Responsible Disclosure

- Secrets (`JWT_ED25519_PRIVATE_KEY_PEM`, `LEASE_ED25519_PRIVATE_KEY_PEM`, `TOTP_AES256_KEY_HEX`, DB passwords, payment webhook secrets) must never appear in Git commits, client bundles, error responses, or application logs.
- Security researchers and operators must report suspected vulnerabilities privately to the platform security lead for triage under `docs/security/INCIDENT_RESPONSE.md`.
