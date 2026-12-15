# MT5 Agent & Trading Execution Operations Runbook

## 1. Zero-Password Customer-Side Execution Architecture

- **Customer Infrastructure**: Customers run the official broker MetaTrader 5 terminal + AURA FX / APEX SNIPER Windows Agent (`agent/`) on their own Windows 10/11 PC or Windows VPS.
- **Zero Cloud Password Custody**:
  - Customers log into MT5 directly inside the official MetaTrader 5 terminal.
  - The cloud database (`mt5_accounts`) has **zero password columns**, and every API endpoint rejects `password`, `mt5Password`, `investorPassword`, or `masterPassword` payloads with `400 MT5_PASSWORD_UPLOAD_FORBIDDEN` (backed by the PostgreSQL PL/pgSQL JSONB redaction guard `[REDACTED_BY_DB_GUARD]`).
  - Outbound HTTPS (`443`) only: customers never open inbound firewall ports or expose MT5 to the Internet.

---

## 2. Subscription Expiration, Offline Leases & `DRAIN_AND_PROTECT`

1. **Signed Entitlement Leases (`Ed25519`)**:
   - The cloud issues short-lived Ed25519-signed leases (`15 min` TTL, bounded offline grace window capped strictly by `subscription.expiresAt` and `license.expiresAt`).
   - Devices verify leases locally against the pinned `LEASE_ED25519_PUBLIC_KEY_PEM` and store device private keys under Windows **DPAPI (`CryptProtectData` CurrentUser)** with SQLite WAL persistence.
2. **`DRAIN_AND_PROTECT` Shutdown Policy**:
   - When a subscription expires, a license is revoked, an account is suspended, or the Agent loses internet beyond the lease grace window:
     - `canExecuteNewTrades` immediately flips to `false` (blocking all new automated entries).
     - `canManageProtectiveExits` remains `true` so local trailing stops/break-even guards continue protecting open trades, and **open customer positions are NEVER force-liquidated automatically** without explicit customer instruction.
   - Emergency `POST /api/v1/trading/kill-switch` and protective `STOP_AUTO_TRADE` jobs remain available to customers even after subscription expiration.

---

## 3. Handling `UNKNOWN` Execution Jobs & Order Reconciliation

To guarantee **zero duplicate real-money orders** across network timeouts or worker restarts:
1. Before calling `mt5.order_send`, the Agent must pass:
   - Local pre-trade `RiskGuard` checks (kill-switch latch, lease validity, symbol whitelist, max lot size, max open positions, daily loss %, total drawdown %, duplicate idempotency cache), **and**
   - Synchronous Cloud CAS fence `POST /api/v1/agent/jobs/:id/start` (`DELIVERED/ACKNOWLEDGED/VALIDATING -> EXECUTING`).
2. If an `EXECUTING` job exceeds its execution timeout without a confirmed result, `sweepTimedOutJobs()` transitions the job to **`UNKNOWN`** with `reconciliation_required = TRUE` (never `FAILED`, never auto-retried, and blocked from `/start` re-execution with `409`).
3. On reconnect, the Agent inspects actual MT5 open positions, pending orders, and terminal deal/order history across all 4 MT5 surfaces (`positions_get`, `orders_get`, `history_deals_get`, `history_orders_get`) and calls `POST /api/v1/agent/jobs/:id/complete` (`status: "SUCCEEDED"` or `"FAILED"`, `resultSummary`) to settle the `UNKNOWN` job and clear `reconciliation_required = FALSE`.

---

## 4. Publishing Authenticode-Signed Windows Agent Updates

1. Build and sign the Windows installer `.exe` using an EV/OV Authenticode code-signing certificate (`signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 ...`) so Windows SmartScreen allows double-click installation cleanly.
2. Compute the exact SHA-256 hex digest (`sha256sum`) and upload the binary to the immutable `https://` release bucket/CDN.
3. As `SUPER_ADMIN` (with TOTP 2FA), publish the release metadata via `POST /api/v1/admin/releases` (`version`, `minProtocolVersion`, `downloadUrl`, `sha256Checksum`, `sizeBytes`, `ed25519Signature`, `isMandatory`, `releaseNotes`, `justification`). Customers and Agents fetch release metadata via `GET /api/v1/releases/latest`.
4. If breaking security protocol changes require forcing older Agents offline until upgraded, raise `MIN_SUPPORTED_AGENT_VERSION` so `POST /api/v1/agent/poll` returns `426`.
