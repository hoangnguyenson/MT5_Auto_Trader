# API Documentation (`/api/v1`) — AURA FX / APEX SNIPER SaaS

## 1. Overview & Versioning

- **Base URL (Local Dev)**: `http://localhost:4000`
- **Base URL (Production)**: `https://api.aurafx.io` (behind HTTPS/TLS termination)
- **Live OpenAPI 3.1 Specification**: `GET /api/v1/openapi.json` (public, rate-limited)
- **Correlation & Tracing**: Every request accepts an optional `X-Request-Id` UUID/string header and always returns `X-Request-Id` in the response headers and error envelopes.
- **Standard Error Envelope**:
  ```json
  {
    "ok": false,
    "error": {
      "code": "ERROR_CODE",
      "message": "Safe human-readable error message",
      "requestId": "019..."
    }
  }
  ```
  Internal stack traces, SQL states, and cryptographic keys are never leaked in error responses.

---

## 2. Authentication & Security Schemes

### 2.1 Customer & Admin Web Sessions (`WebBearerJwt`)
- **Access Token**: Short-lived (15 min) EdDSA (`Ed25519`) JWT with `aud: "web-api"`, held strictly in browser memory (never persisted to `localStorage`).
- **Refresh Token**: Single-use opaque token (`aurafx_rt`; `HttpOnly; Secure; SameSite=Strict; Path=/api/v1/auth` cookie for Web SPA, or JSON body with `X-Client-Platform: desktop-agent` for Desktop bootstrap), backed by token-family reuse detection in `user_sessions`.
- **CSRF Defense**: Cookie-authenticated mutations (`/api/v1/auth/refresh`, `/api/v1/auth/logout`) enforce `Origin` / `Referer` allowlisting plus double-submit `X-CSRF-Token` matching the `aurafx_csrf` (`SameSite=Strict; Path=/`) cookie.
- **Admin Step-Up MFA**: All `/api/v1/admin/*` endpoints enforce `ADMIN` or `SUPER_ADMIN` RBAC **and** an MFA-verified session (`mfaVerified === true` via RFC 6238 TOTP 2FA).

### 2.2 Customer-Side MT5 Execution Agent (`AgentSignedAuth`)
All `/api/v1/agent/*` endpoints enforce 3-layer cryptographic authentication:
1. `Authorization: Bearer <EdDSA JWT with aud="mt5-agent">` (bound to `sub=userId` and `did=deviceId` against live `device_sessions`).
2. `X-Device-Id`, `X-Timestamp` (epoch ms within **`±60,000 ms` (`±60s`)** clock-skew window), `X-Nonce` (unique single-use nonce recorded in `agent_request_nonces` with `180s` TTL), and `X-Agent-Version` (checked against `MIN_SUPPORTED_AGENT_VERSION`, returning `426` when outdated).
3. `X-Signature-Ed25519`: Base64 Ed25519 signature computed using the device's Windows DPAPI-protected private key over the **6-line** canonical string:
   ```text
   METHOD\nPATH_WITH_QUERY\nX-Device-Id\nX-Timestamp\nX-Nonce\nSHA256_HEX(RAW_BODY)
   ```

---

## 3. Endpoint Reference

### 3.1 Health & Specification
| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/health/live` | Public | Process liveness check (`status: "LIVE"`). |
| `GET` | `/health/ready` | Public | Database pool readiness probe (`SELECT 1` on PostgreSQL 16 -> `status: "READY"`). |
| `GET` | `/api/v1/openapi.json` | Public (Rate-limited) | Machine-readable OpenAPI 3.1 specification. |

### 3.2 Authentication & Account Security (`/api/v1/auth`, `/api/v1/users`)
| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/api/v1/auth/register` | Public | Register account (`Argon2id` 64 MiB/t=3, requires `acceptRiskDisclosure: true`, optional `referralCode`). |
| `POST` | `/api/v1/auth/verify-email` | Public | Verify email token and activate user status. |
| `POST` | `/api/v1/auth/resend-verification` | Public | Resend single-use email verification token. |
| `POST` | `/api/v1/auth/login` | Public | Authenticate via email/password (+ `totpCode` if 2FA enabled). Brute-force protected (`423 ACCOUNT_LOCKED`). |
| `POST` | `/api/v1/auth/refresh` | Cookie + CSRF / Token | Rotate single-use refresh token and mint fresh 15-min Ed25519 `web-api` JWT. |
| `POST` | `/api/v1/auth/logout` | Cookie + CSRF / Bearer | Revoke current session and clear cookies. |
| `POST` | `/api/v1/auth/logout-all` | `WebBearerJwt` | Revoke all active web sessions for the authenticated user. |
| `POST` | `/api/v1/auth/forgot-password` | Public | Issue single-use SHA-256 hashed password reset token. |
| `POST` | `/api/v1/auth/reset-password` | Public | Reset password with Argon2id and revoke all prior sessions. |
| `POST` | `/api/v1/auth/change-password` | `WebBearerJwt` | Verify current password, update Argon2id hash, revoke other sessions. |
| `POST` | `/api/v1/auth/mfa/totp/setup` | `WebBearerJwt` | Provision AES-256-GCM encrypted RFC 6238 TOTP secret. |
| `POST` | `/api/v1/auth/mfa/totp/enable` | `WebBearerJwt` | Verify 6-digit `totpCode`, activate 2FA, and return MFA-verified JWT. |
| `POST` | `/api/v1/auth/mfa/totp/disable` | `WebBearerJwt` | Disable TOTP 2FA (`currentPassword` + `totpCode`; strictly blocked for `ADMIN` / `SUPER_ADMIN`). |
| `POST` | `/api/v1/auth/mfa/totp/challenge` | Public (Challenge Token) | Complete 2-step TOTP challenge (`mfaChallengeToken` + `totpCode`) after Google OAuth PKCE login. |
| `GET` | `/api/v1/auth/google/start` | Public | Initiate Google OAuth 2.0 PKCE `S256` authorization URL. |
| `POST` | `/api/v1/auth/google/callback` | Public | Exchange PKCE authorization code + state for session or MFA challenge. |
| `GET` | `/api/v1/users/me` | `WebBearerJwt` | Retrieve tenant profile, active roles, and TOTP status. |
| `PATCH` | `/api/v1/users/me` | `WebBearerJwt` | Update `fullName`, `countryCode`, `preferredCurrency`, `timezone`. |
| `GET` | `/api/v1/users/me/sessions` | `WebBearerJwt` | List tenant sessions under PostgreSQL `FORCE RLS`. |
| `DELETE` | `/api/v1/users/me/sessions/:id` | `WebBearerJwt` | Revoke a specific session owned by the tenant. |

### 3.3 Plans, Subscriptions, Payments & 15% Affiliate Time Extension
| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/v1/plans` | Public | Dual-currency (`VND`, `USD`) & dual-model (`FIXED_DURATION`, `RECURRING`) catalog + provider capability matrix. |
| `GET` | `/api/v1/plans/:idOrCode` | Public | Detailed plan features, entitlements, and prices. |
| `GET` | `/api/v1/subscriptions/me` | `WebBearerJwt` | Active subscription, compiled 17-feature entitlements, and primary license. |
| `GET` | `/api/v1/subscriptions/history` | `WebBearerJwt` | Historical subscriptions and lifecycle events. |
| `POST` | `/api/v1/subscriptions/trial` | `WebBearerJwt` | One-time 7-day `FREE` Demo Trial activation (`DEMO_ONLY` MT5 limit). |
| `POST` | `/api/v1/subscriptions/checkout` | `WebBearerJwt` | Idempotent checkout creation (`providerCode`: `STRIPE`, `PAYPAL`, `MOMO`, `VNPAY`, `SEPAY_VIETQR`, `SANDBOX_SIM` in non-prod; `recurringConsent` boolean). |
| `POST` | `/api/v1/subscriptions/cancel` | `WebBearerJwt` | Cancel recurring auto-renewal at period end or immediately. |
| `POST` | `/api/v1/payments/webhook/:provider` | Signature Verified | Idempotent webhook ingestion (`payment_webhook_events`), amount/currency/order reconciliation, subscription activation, and 15% affiliate time accrual. |
| `GET` | `/api/v1/payments/history` | `WebBearerJwt` | Tenant orders, payment transactions, invoices, and refunds. |
| `GET` | `/api/v1/affiliate/me` | `WebBearerJwt` | Referral code, normalized base-second balance, converted days for current plan tier, and event ledger. |
| `POST` | `/api/v1/affiliate/extend-time` | `WebBearerJwt` | Redeem non-withdrawable time credit to extend active paid subscription expiry. |
| `POST` | `/api/v1/affiliate/withdraw` | `WebBearerJwt` | Always returns `403 AFFILIATE_CASH_WITHDRAWAL_PROHIBITED` (policy enforcement). |

### 3.4 Licensing, Zero-Password MT5 Registry & Trading Control
| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/v1/licenses/me` | `WebBearerJwt` | License status, activated device count/limit, and device roster. |
| `POST` | `/api/v1/licenses/activate` | `WebBearerJwt` | Enroll Windows Agent device via Ed25519 PoP signature; issues `mt5-agent` tokens + signed lease. |
| `POST` | `/api/v1/licenses/validate` | `WebBearerJwt` | Validate device & mint fresh Ed25519 signed entitlement lease. |
| `POST` | `/api/v1/licenses/deactivate` | `WebBearerJwt` | Deactivate device slot and revoke device sessions. |
| `POST` | `/api/v1/mt5/accounts` | `WebBearerJwt` | Register MT5 account metadata (`mt5Login`, `brokerName`, `brokerServer`, `accountMode`). Rejects any password field with `400 MT5_PASSWORD_UPLOAD_FORBIDDEN`. |
| `GET` | `/api/v1/mt5/accounts` | `WebBearerJwt` | List tenant MT5 accounts, live heartbeat states, and trading configs. |
| `GET` | `/api/v1/mt5/accounts/:id/status` | `WebBearerJwt` | Detailed MT5 connection status and telemetry. |
| `PATCH` | `/api/v1/mt5/accounts/:id/config` | `WebBearerJwt` | Update `strategyMethod`, `symbols`, `entryTimeframe`, risk/lot/drawdown ceilings, and `killSwitchScope`. |
| `POST` | `/api/v1/mt5/accounts/:id/disconnect` | `WebBearerJwt` | Disable auto-trading, mark account disconnected, and queue `STOP_AUTO_TRADE`. |
| `DELETE` | `/api/v1/mt5/accounts/:id` | `WebBearerJwt` | Unbind (`UNBOUND`) MT5 account while preserving financial/execution audit history. |
| `GET` | `/api/v1/trading/jobs` | `WebBearerJwt` | List tenant 11-state execution jobs. |
| `POST` | `/api/v1/trading/jobs` | `WebBearerJwt` | Enqueue idempotent execution job (`START_AUTO_TRADE`, `STOP_AUTO_TRADE`, `APPLY_CONFIG`, `CLOSE_BOT_POSITION`, `KILL_SWITCH_FLATTEN_BOT`, `KILL_SWITCH_FLATTEN_ALL`, `RECONCILE_ACCOUNT`). |
| `POST` | `/api/v1/trading/kill-switch` | `WebBearerJwt` | Latch/unlatch Emergency Kill-Switch (permitted even when subscription is expired). |
| `GET` | `/api/v1/trading/history` | `WebBearerJwt` | Reconciled broker execution records & audit trail. |

### 3.5 Agent Communication Gateway & Signed Releases
| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/api/v1/agent/token/refresh` | Device Refresh Token + Ed25519 Sig | Rotate single-use device refresh token with clone/reuse trap (`CLONE_SUSPECTED_TOKEN_REUSE`). |
| `POST` | `/api/v1/agent/mt5/verify-ownership` | `AgentSignedAuth` | Bind & verify live local MT5 terminal ownership (`status: ACTIVE`, `connection_state: ONLINE`) without passwords. |
| `POST` | `/api/v1/agent/poll` | `AgentSignedAuth` | Poll fresh signed lease, safety-clamped MT5 configs, and `QUEUED -> DELIVERED` jobs. |
| `POST` | `/api/v1/agent/heartbeat` | `AgentSignedAuth` | Report local MT5 terminal state, balance/equity/drawdown, and open bot positions. |
| `POST` | `/api/v1/agent/events` | `AgentSignedAuth` | Ingest structured MT5 execution telemetry & diagnostic events (`1..100` events/batch). |
| `POST` | `/api/v1/agent/jobs/:id/ack` | `AgentSignedAuth` | Acknowledge job (`DELIVERED -> ACKNOWLEDGED` / `VALIDATING`). |
| `POST` | `/api/v1/agent/jobs/:id/start` | `AgentSignedAuth` | Atomic Cloud CAS fence (`DELIVERED/ACKNOWLEDGED/VALIDATING -> EXECUTING`) required prior to `mt5.order_send`. |
| `POST` | `/api/v1/agent/jobs/:id/complete` | `AgentSignedAuth` | Report terminal execution outcome (`SUCCEEDED`, `FAILED`, `UNKNOWN`) or reconcile `UNKNOWN` jobs. |
| `GET` | `/api/v1/releases/latest` | Public | Latest active Windows Agent version, SHA-256 checksum, Authenticode status, and Lease Ed25519 Public Key PEM. |
| `GET` | `/api/v1/releases/download-installer` | Public | Stream local verified installer `.exe` or `302` redirect to verified `https://` release CDN. |

### 3.6 Phase 8 Audited Admin Control Plane (`/api/v1/admin/*`)
All routes below require `ADMIN` or `SUPER_ADMIN` role **plus** `mfaVerified: true` TOTP 2FA, require an administrative `justification` (`5..500` chars) on mutations, and append immutable records to `audit_logs` + `admin_actions`:
- `GET /api/v1/admin/dashboard/summary` — Executive KPIs (currency-isolated `VND` & `USD` MRR and 30-day net revenue), active MT5 connections, job counters, and health.
- `GET /api/v1/admin/users`, `GET /api/v1/admin/users/:id`, `POST /api/v1/admin/users/:id/suspend`, `POST /api/v1/admin/users/:id/reactivate`, `POST /api/v1/admin/users/:id/roles` (`SUPER_ADMIN` only).
- `GET /api/v1/admin/subscriptions`, `POST /api/v1/admin/subscriptions/grant`, `POST /api/v1/admin/subscriptions/:id/adjust`, `POST /api/v1/admin/subscriptions/sweep-expirations`.
- `GET /api/v1/admin/payments`, `GET /api/v1/admin/webhooks`, `POST /api/v1/admin/payments/:id/refund` (`SUPER_ADMIN` only).
- `GET /api/v1/admin/licenses`, `POST /api/v1/admin/licenses/issue`, `POST /api/v1/admin/licenses/:id/revoke`.
- `GET /api/v1/admin/mt5/overview`, `GET /api/v1/admin/system/health`, `GET|PUT /api/v1/admin/system/safety-limits`.
- `GET /api/v1/admin/audit-logs`, `POST /api/v1/admin/releases` (`SUPER_ADMIN` only; public release reads are served via `GET /api/v1/releases/latest`).
