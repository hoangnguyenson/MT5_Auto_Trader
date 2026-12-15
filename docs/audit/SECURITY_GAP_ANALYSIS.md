# SECURITY GAP ANALYSIS (`SECURITY_GAP_ANALYSIS.md`)

- **Document ID**: `AUDIT-03`
- **Task**: `TASK 01 — Existing Project Audit` (Phase 0)
- **Date**: `2026-12-11`
- **Severity Scale**: `CRITICAL` | `HIGH` | `MEDIUM` | `LOW` | `INFORMATIONAL` (per Master Project Rule Section 13)

---

## 1. Severity Summary

| Severity | Count | Production Launch Blocker? |
|---|---:|---|
| **CRITICAL** | **7** | **YES — Must be 100% eliminated before staging/production** |
| **HIGH** | **9** | **YES — Must be 100% resolved before production readiness** |
| **MEDIUM** | **6** | Should be resolved during Tasks 04–12 |
| **LOW** | **3** | Tracked & scheduled hardening |
| **INFORMATIONAL** | **2** | Legal/compliance & operational governance |
| **TOTAL** | **27** | |

---

## 2. CRITICAL Findings (`7`)

### `SEC-CRIT-01` — Unverified Self-Service Free Money Deposit Endpoint
- **Severity**: `CRITICAL`
- **Location**: `fx-bot-web/server/app.ts` lines `1138–1177` (`POST /api/v1/wallet/confirm-demo-deposit`)
- **Evidence**: Any authenticated `USER` can call `POST /api/v1/wallet/usdt/create-order` with `{"amountUsd": 20000}` and immediately call `POST /api/v1/wallet/confirm-demo-deposit` with `{"orderId": "..."}`. The server unconditionally sets `order.status = 'COMPLETED'` and adds `+$20,000` to `user.usdBalance`, enabling free purchase of `PRO 12M ($1,100)` and automatic `15%` affiliate commission minting (`+$165`) to a referrer account.
- **Violation**: Master Project Rules **#6, #7, #8, #9** (*Never trust frontend payment confirmation; all payments must be verified via trusted provider webhooks*).
- **Target Remediation**: Remove `/confirm-demo-deposit` completely; implement signed, idempotent payment-provider webhooks (`TASK 06–07`).

### `SEC-CRIT-02` — Hardcoded JWT HMAC Fallback Secret + Serverless JWT State Re-Hydration
- **Severity**: `CRITICAL`
- **Location**: `fx-bot-web/server/app.ts` line `31` (`TOKEN_SECRET`) and lines `60–85, 177–189, 207–242`
- **Evidence**:
  1. `const TOKEN_SECRET = process.env.JWT_SECRET || 'aurafx_hmac_secret_2026_pro';` — if `JWT_SECRET` is unset in any environment, tokens are signed with a known hardcoded string.
  2. Tokens are valid for **365 days** (`exp: Date.now() + 365 * 86400 * 1000`) with non-constant-time string comparison (`sig !== expected`).
  3. In `getAuthUser()` (`app.ts:207-242`), if the user ID is not present in `/tmp/aurafx-data/db.json` (e.g., after a serverless cold start), the server **creates a persistent user record directly from the JWT claims** (`role`, `usdBalance`, `commissionBalance`, `sub.tier`, `sub.expiresAt`). Forging one token grants `ADMIN` privileges and arbitrary balances.
- **Violation**: Master Project Rules **#5, #6, #7**.
- **Target Remediation**: Mandatory KMS/env-injected asymmetric or high-entropy secrets (fail-closed startup if missing), short-lived `15m` access tokens + rotating database-backed refresh tokens, zero state re-hydration from client tokens (`TASK 03–04`).

### `SEC-CRIT-03` — Hardcoded Default `ADMIN` Account (`admin@aurafx.vn` / `admin123`) Auto-Seeded in Production
- **Severity**: `CRITICAL`
- **Location**: `fx-bot-web/server/db.ts` lines `602–628` and `677–688`
- **Evidence**: `loadDb()` calls `createInitialSeed()` and **re-injects** `admin@aurafx.vn` with password `admin123` (`role: 'ADMIN'`, `AURA-ELIT-0001-ROOT`) whenever that email is missing from `db.json`. Anyone on the public Internet can log into `https://aura-fx-pro.vercel.app` as `admin@aurafx.vn` / `admin123` and view all users, MT5 logins, balances, and SMTP settings.
- **Violation**: Master Project Rules **#5, #10, #11**.
- **Target Remediation**: Never seed default admin passwords in code; bootstrap initial `SUPER_ADMIN` exclusively via one-time CLI/environment provisioning with Argon2id + mandatory MFA (`TASK 03–05`).

### `SEC-CRIT-04` — Unauthenticated Host-Header Auth Bypass on `/api/v1/auth/local-quick-setup`
- **Severity**: `CRITICAL`
- **Location**: `fx-bot-web/server/app.ts` lines `824–876`
- **Evidence**: `isLocalLoopback` checks `host.startsWith('localhost') || host.startsWith('127.0.0.1')` using the HTTP `Host` header (`req.headers.host`). If `isLocalLoopback` is true, line `845` **skips both Admin JWT authentication and `adminPassword` verification**, allowing an unauthenticated caller crafting `Host: localhost` (where permitted by proxy/container routing) to overwrite `db.authSettings.googleClientId`, `smtpUser`, and `smtpAppPassword` (hijacking Google OAuth login and outbound OTP emails).
- **Violation**: Master Project Rules **#5, #7**.
- **Target Remediation**: Delete `/api/v1/auth/local-quick-setup`; manage OAuth and mail credentials strictly through server-side secret management (`TASK 04, TASK 12`).

### `SEC-CRIT-05` — Ephemeral `/tmp` Database & Ephemeral Ed25519 Signing Key on Serverless
- **Severity**: `CRITICAL`
- **Location**: `fx-bot-web/server/db.ts` lines `16–23, 110–124, 664–703` and `server/mail_oauth.ts` lines `37–39`
- **Evidence**: On Vercel (`IS_SERVERLESS = true`), `db.json` and `ed25519_keys.json` are written to `os.tmpdir()/aurafx-data`, while `otpStore`, `magicTokenIndex`, and `handoffStore` are Node.js `Map` objects in RAM. Container recycling wipes customer accounts, MT5 bindings, transaction ledgers, and regenerates a brand-new Ed25519 private key (breaking any pinned desktop signature check). Concurrent requests also suffer non-atomic read-modify-write race conditions.
- **Violation**: Master Project Rule **Phase 9** (*Do not store persistent customer data exclusively on ephemeral container disks*).
- **Target Remediation**: Migrate all persistent state to managed **PostgreSQL 16** with ACID transactions and store Ed25519 signing keys in secret management (`TASK 03–08`).

### `SEC-CRIT-06` — Desktop Client Offline License Bypass & Editable Plaintext `auth_session.json`
- **Severity**: `CRITICAL`
- **Location**: `d:\MT5_Auto_Trader\auth_license.py` lines `24–25, 38, 454–498, 731–764, 864–896`
- **Evidence**:
  1. `REQUIRE_ONLINE_SERVER_ONLY = False` allows any user to select `"OFFLINE"` server mode, self-register infinite 7-day trials, or edit `"tier": "PRO"` and `"expiresAt": "2099-01-01T00:00:00Z"` inside plaintext `auth_session.json` to unlock 100% of VIP features offline for 365 days (`lease_expires_ts = time.time() + 365 * 86400` at line `755`).
  2. `PINNED_ED25519_PUBLIC_KEY_PEM = ""` uses Trust-On-First-Use (TOFU) by accepting `body["ed25519PublicKey"]` from the HTTP response (`auth_license.py:810-811, 1424-1425`), allowing a local proxy/`hosts`-file spoofed server to supply its own Ed25519 public key and sign valid license leases.
- **Violation**: Master Project Rules **#6, #7** & Phase 5 License Security.
- **Target Remediation**: Set `REQUIRE_ONLINE_SERVER_ONLY = True` in commercial builds, hard-pin the production Ed25519 public key (with key-ID rotation support), protect local tokens with Windows **DPAPI** (`CryptProtectData`), and enforce server-issued short-lived signed entitlement leases (`TASK 08–10`).

### `SEC-CRIT-07` — Weak Static-Salted SHA-256 Passwords & Plaintext Secrets on Disk
- **Severity**: `CRITICAL`
- **Location**: `fx-bot-web/server/db.ts` lines `101–103`, `server/app.ts` lines `858–866, 985–1000`, `d:\MT5_Auto_Trader\auth_license.py` lines `192–193`, and `d:\MT5_Auto_Trader\config.py` lines `721–723, 1099–1101`
- **Evidence**:
  1. User passwords are hashed with a single fast SHA-256 round and a hardcoded global salt (`sha256("aurafx_salt_" + pw)`), vulnerable to multi-GH/s GPU cracking.
  2. `smtpAppPassword` and `resendApiKey` are saved in plaintext inside `db.json`.
  3. `BotConfig.mt5_password` is saved in plaintext inside `bot_config.json` if entered by the user.
- **Violation**: Master Project Rules **#5, #12**, Phase 3 (Argon2id requirement), and Phase 6 (MT5 credential security).
- **Target Remediation**: Use **Argon2id** (`memoryCost >= 64 MiB`) for all SaaS passwords, eliminate `db.authSettings` plaintext secrets, default to local MT5 IPC attachment without storing `mt5_password` (and encrypt any local sensitive config via Windows DPAPI / AES-256-GCM) (`TASK 04, TASK 09`).

---

## 3. HIGH Findings (`9`)

| ID | Title | Location | Technical Risk & Remediation Task |
|---|---|---|---|
| `SEC-HIGH-01` | **Blind Order Retry Across Filling Modes Without Broker Reconciliation** | `mt5_engine.py:1150-1188` | `execute_signal()` retries `mt5.order_send()` across `FOK -> IOC -> RETURN` whenever `retcode != DONE`. On IPC/network timeout (`None` / `10012` / `10031`), retrying without checking `positions_get()` / `history_deals_get()` risks **duplicate real-money trades**. Fix in `TASK 10`. |
| `SEC-HIGH-02` | **Emergency `close_all_positions()` Closes Non-Bot / Manual Positions** | `mt5_engine.py:3580-3609` | Iterates all `mt5.positions_get()` without filtering `pos.magic == self.config.magic_number` and ignores `order_send` failure codes — closing customer manual trades or other EAs on the same MT5 account. Fix in `TASK 10`. |
| `SEC-HIGH-03` | **In-Memory-Only Duplicate Order Guards Lost on Process Restart** | `mt5_engine.py:198, 4138-4144, 4308` | `last_entry_candle_time` and `last_trade_time` are not persisted to local SQLite; a crash/restart within the same M15/H1 candle after a fast trade close can re-enter on the same bar. Fix in `TASK 10`. |
| `SEC-HIGH-04` | **Zero Rate Limiting or Brute-Force Protection on Auth, OTP, & License Endpoints** | `fx-bot-web/server/app.ts` (all routes) | `/api/v1/auth/login`, `/register`, `/email-otp/request` (only 10s per-email memory check), `/bot/verify`, and `/desktop-handoff/poll/:code` have no IP/account rate limiting or lockout. Fix in `TASK 04 & TASK 08`. |
| `SEC-HIGH-05` | **Google OAuth 2.0 Implicit Flow (`response_type=token`) Without Signed CSRF `state` or PKCE** | `server/app.ts:602-615`, `mail_oauth.ts:418-468` | Uses deprecated OAuth Implicit Grant exposing access tokens in URL fragments, does not verify `aud` when `accessToken` is used (`userinfo` endpoint doesn't return `aud`!), and passes unsigned JSON in `state` (login CSRF / handoff hijacking risk). Fix in `TASK 04` (Authorization Code + PKCE + signed `state`). |
| `SEC-HIGH-06` | **Auto-Registration inside `POST /api/v1/auth/login` Without Email Verification** | `server/app.ts:428-442` | Typoing an email during login silently registers a new account and activates a trial without verifying email ownership, polluting tenant records and enabling referral/trial abuse. Fix in `TASK 04`. |
| `SEC-HIGH-07` | **Wildcard `cors()` Configuration & Missing Security Headers** | `server/app.ts:33` | `app.use(cors())` allows arbitrary origins (`Access-Control-Allow-Origin: *`), and `helmet` / CSP / HSTS / `X-Request-Id` headers are absent. Fix in `TASK 04 & TASK 12`. |
| `SEC-HIGH-08` | **Static Hardware Fingerprint (`MachineGuid` SHA-256) Used as Sole Device Identity** | `auth_license.py:172-190`, `server/app.ts:1581, 1704-1713` | `hwidHash` is deterministic from `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid` + hostname and sent as a plain string; cloned Windows VPS images share the same `MachineGuid`, and any caller knowing `licenseKey` + `hwidHash` can impersonate the device. Fix in `TASK 08` (per-device Ed25519/ECDSA keypair + revocable device session tokens). |
| `SEC-HIGH-09` | **Installer Downloads Python & Pip Wheels Without Pinned SHA-256 Checksums or Code Signing** | `installer_builder/SetupWizard.cs:86-87`, `requirements.txt:2-8`, `package_installer.py:172-194` | `Setup_Apex_Sniper_VIP.exe` is unsigned unless `CODESIGN_PFX_PATH` is manually set, and `requirements.txt` uses `>=` unpinned ranges without `--require-hashes` (supply-chain risk). Fix in `TASK 10 & TASK 12`. |

---

## 4. MEDIUM, LOW & INFORMATIONAL Findings (`11`)

### MEDIUM (`6`)
1. **`SEC-MED-01` — No Audit Log Trail for Admin, Billing, or License Actions** (`server/app.ts:1894-2071`): Admin balance adjustments, plan grants, and HWID resets leave no immutable actor/IP/before-after audit trail (`TASK 03, TASK 05, TASK 11`).
2. **`SEC-MED-02` — Bearer JWT Stored in Browser `localStorage`** (`src/context/AuthContext.tsx:72, 139`): Vulnerable to token theft if any XSS occurs (`TASK 04` — move refresh token to `HttpOnly; Secure; SameSite=Strict` cookie + short-lived in-memory access token).
3. **`SEC-MED-03` — Global `mt5Login` Uniqueness Without `brokerServer` Scope** (`server/app.ts:1362`): `db.mt5Bindings.some(b => b.mt5Login === cleanLogin)` blocks two different customers on different brokers who happen to have the same numeric MT5 login ID, and enables login enumeration (`TASK 03 & TASK 09` — scope by `(mt5_login, broker_server)` + ownership verification).
4. **`SEC-MED-04` — Monthly Rebind Quota Counter Never Resets & HWID Reset Has No Cooldown** (`server/app.ts:1420-1452`): `rebindCountThisMonth` increments forever without a billing-month reset, while `/api/v1/licenses/reset-hwid` allows unlimited instant VPS sharing (`TASK 08`).
5. **`SEC-MED-05` — Hardcoded Dev Filesystem Path Inside Production API** (`server/app.ts:267`): `resolveInstallerExePath()` checks `'d:\\MT5_Auto_Trader\\Output_Installer\\Setup_Apex_Sniper_VIP.exe'` directly inside server code (`TASK 09 & TASK 12` — serve versioned signed releases from Object Storage / CDN).
6. **`SEC-MED-06` — Unsafe Deserialization Formats (`pickle.load` & `torch.load`) for Local Cache/Weights** (`backtest_engine.py:4`, `ai_learner.py:48`): Safe only while written locally, but risky if cloud model updates ever distribute `.pkl`/`.pt` files without `weights_only=True` / `safetensors` and Ed25519 manifest signature checks (`TASK 09–10`).

### LOW (`3`)
1. **`SEC-LOW-01` — Floating-Point Arithmetic Used for Monetary Balances & Commission Calculations** (`server/app.ts:121, 1157, 1204-1207`): Uses JavaScript `Number` floats with `.toFixed(2)` instead of exact integer minor units (`BIGINT` cents / VND dong) (`TASK 03 & TASK 06`).
2. **`SEC-LOW-02` — Broad `except Exception: pass` Blocks in Desktop Client** (`mt5_engine.py:224, 547, 800`, `auth_license.py:451`): Swallows unexpected disk/JSON corruption errors silently (`TASK 10`).
3. **`SEC-LOW-03` — Raw Error Messages Returned Directly to HTTP Clients** (`server/app.ts:649, 702, 801, 1025`): `res.status(400).json({ error: (err as Error).message })` can leak internal SMTP/stack details (`TASK 04 & TASK 07`).

### INFORMATIONAL / COMPLIANCE (`2`)
1. **`SEC-INFO-01` — Synthetic Marketing Performance Showcase Labeled `"Verified"`** (`fx-bot-web/server/db.ts:463-595`, `MasterAccountLabel: 'Exness Real #148920*** (Verified)'`, `activeTerminalsCount: 1284`): Presenting procedurally generated trade curves as a `"Verified"` live Exness Real account creates severe **consumer-protection and financial-advertising liability** in both Vietnam and international jurisdictions. Must be clearly labeled as backtest/illustrative simulation or replaced with verifiable audited metrics, accompanied by mandatory financial risk disclosures (Master Rule Section 17).
2. **`SEC-INFO-02` — Dead Legacy `/api/v1/admin/withdrawals/:id/approve` Route** (`server/app.ts:1913, 2028-2043`): Leftover USDT withdrawal admin endpoint conflicts with the confirmed business rule that affiliate rewards are strictly non-withdrawable software time-extension credits.
