# Admin Operations Guide — AURA FX / APEX SNIPER SaaS

## 1. Administrative Roles & Mandatory MFA Policy

The platform implements three strict RBAC roles:
- `USER`: Customer tenant role. Strictly isolated to own records under PostgreSQL `FORCE ROW LEVEL SECURITY`. Zero access to `/api/v1/admin/*`.
- `ADMIN`: Operational support role. Requires active **RFC 6238 TOTP 2FA (`mfaVerified === true`)** on every session. Can inspect executive KPIs, search users, suspend/reactivate customer accounts (excluding `SUPER_ADMIN`), grant/adjust subscriptions, inspect payments/webhooks/MT5 status, issue/revoke licenses, and inspect/update trading safety limits as permitted by RBAC permissions. Cannot assign roles (`SUPER_ADMIN` only), issue payment refunds (`SUPER_ADMIN` only), or publish Windows Agent binaries (`SUPER_ADMIN` only).
- `SUPER_ADMIN`: Highest privileged role. Requires active **RFC 6238 TOTP 2FA (`mfaVerified === true`)**. Exclusive authority over role assignment (`POST /api/v1/admin/users/:id/roles`), audited financial refunds (`POST /api/v1/admin/payments/:id/refund`), and Authenticode Windows Agent release publishing (`POST /api/v1/admin/releases`).

> **Security Rule**: `ADMIN` and `SUPER_ADMIN` accounts are blocked from disabling TOTP 2FA (`POST /api/v1/auth/mfa/totp/disable` returns `403`), and an `ADMIN` cannot suspend a `SUPER_ADMIN` or suspend their own session. Every admin mutation requires a `justification` string (`5..500` chars, optional `ticketReference`).

---

## 2. Routine Administrative Workflows

### 2.1 User Suspension & Emergency Account Containment
- **Endpoint / UI**: Admin Console -> *Users* -> **Suspend** (`POST /api/v1/admin/users/:id/suspend` with mandatory `justification`).
- **Immediate Cascading Effect**:
  1. Sets user status to `SUSPENDED` and revokes all active `user_sessions` and `device_sessions`.
  2. Suspends active licenses and revokes active devices.
  3. Disables `auto_trade_enabled = FALSE` across all customer `trading_configurations`, marks `mt5_accounts` as `OFFLINE`, and cancels any pre-execution (`CREATED/QUEUED/DELIVERED/ACKNOWLEDGED/VALIDATING`) trading jobs.
  4. Next Agent poll/lease check immediately flips `canExecuteNewTrades = false` while leaving existing broker positions untouched for customer manual control in MT5.

### 2.2 Audited Subscription Grants & Adjustments
- **Grant Complementary / Enterprise Plan**: `POST /api/v1/admin/subscriptions/grant` (requires `targetUserId`, `planCode`, `durationDays`, optional `currency`, and `justification`). Creates an active subscription, entitlement snapshot, and license atomically.
- **Adjust Existing Subscription**: `POST /api/v1/admin/subscriptions/:id/adjust` (`action`: `CHANGE_PLAN`, `EXTEND_EXPIRY`, `CANCEL_SUBSCRIPTION`, `EXPIRE_NOW`, `SUSPEND_SUBSCRIPTION`, or `REACTIVATE_SUBSCRIPTION`, optional `planCode` / `extendDays`, and mandatory `justification`).

### 2.3 Global Trading Safety Policy (Platform-Wide Circuit Breaker)
- **Endpoint / UI**: Admin Console -> *Safety & Audit* -> **Global Trading Safety Policy** (`PUT /api/v1/admin/system/safety-limits` with mandatory `justification`).
- **Configurable Fields**:
  - `globalTradingEnabled`: Setting to `false` halts **all** new automated trade entries platform-wide on the next Agent lease refresh (`effectiveStatus: "GLOBAL_SAFETY_HALTED"`, `canExecuteNewTrades: false`) without closing existing open broker positions.
  - `maxLotCapCeiling`, `maxOpenPositionsCeiling`, `maxRiskPerTradePctCeiling`, `maxDailyLossPctCeiling`, `maxTotalDdPctCeiling`, `maxConcurrentJobsPerAccount`: Hard runtime ceilings clamped onto every signed Agent lease and `POST /api/v1/agent/poll` configuration bundle.

### 2.4 Audit Ledger & Hash-Chain Verification
Every administrative mutation writes both an `admin_actions` record and an append-only `audit_logs` record linked via `prev_hash -> entry_hash` (`SHA-256`).
- Inspect `GET /api/v1/admin/audit-logs` or the *Audit Ledger* tab to confirm `chainVerification.valid === true` continuously.
