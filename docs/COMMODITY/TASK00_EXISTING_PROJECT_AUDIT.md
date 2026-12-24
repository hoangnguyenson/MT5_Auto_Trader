# TASK 00 — EXISTING PROJECT AUDIT (`AutoTrade FX` / `Apex Sniper VIP`)

- **Audit Date**: `2026-12-23`
- **Audit Mode**: **100% READ-ONLY** (Zero source code, schema, migration, test, or configuration files modified)
- **Audited Repositories**:
  1. **Monorepo Backend + Customer-Side Agent Wrapper + Legacy FX/AI Bot**: `D:\MT5_Auto_Trader`
  2. **Production React 19 SaaS Web Dashboard**: `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web` *(plus earlier standalone prototype inspected at `C:\Users\gland\.gemini\antigravity\scratch\fx-bot-web`)*

---

## 1. Executive Audit Findings (Verified Facts vs. Specification Assumptions)

1. **Backend Runtime is Node.js 22 + TypeScript + Express + Drizzle ORM (NOT Python FastAPI)**:
   - Specification Section 3.1 logically sketched `FastAPI | PostgreSQL | Redis | WebSocket`.
   - **Verified Reality**: `D:\MT5_Auto_Trader\backend` (`@apex-sniper/saas-backend`, `package.json#L1-L44`) is a production-hardened **Node.js 22 TypeScript Modular Monolith** running Express `4.21.2`, Drizzle ORM `0.39.3`, `pg` `8.13.3`, Zod `3.24.2`, `@node-rs/argon2` `2.0.2`, Helmet `8.0.0`, and Node `crypto` Ed25519 (`backend/src/security/crypto.ts`).
2. **Database is PostgreSQL 16.6 with 41 Canonical Tables & 5-Role `FORCE ROW LEVEL SECURITY`**:
   - **Verified Reality**: `backend/src/db/schema/index.ts` (`CANONICAL_41_TABLES`) and migrations `0001_initial_foundation.sql` + `0002_triggers_roles_and_rls.sql` enforce a 5-role PostgreSQL security boundary (`app_migrator`, `app_login`, `app_rw`, `app_audit_definer`, `app_lookup_definer`), `ENABLE` + `FORCE ROW LEVEL SECURITY` on all 41 tables, advisory-locked SHA-256 hash-chained `audit_logs`, and automatic DB-level JSONB secret redaction (`fn_redact_sensitive_jsonb`).
   - **Critical Naming Collision Identified**: `public.orders` ALREADY EXISTS in `backend/src/db/schema/billing.ts#L128-L173` for SaaS subscription checkout orders. All Commodity trading tables MUST use the `commodity_*` prefix (`commodity_orders`, `commodity_fills`, `commodity_positions`, etc.).
3. **Agent Transport is Outbound-Only Signed HTTPS Polling (NOT Persistent Cloud WebSockets)**:
   - **Verified Reality**: `agent/cloud_client.py` (`SignedAgentCloudClient`) and `backend/src/modules/agent_gateway/agent_gateway.service.ts` implement outbound HTTPS polling (`POST /api/v1/agent/poll` with PostgreSQL `FOR UPDATE SKIP LOCKED`), canonical Ed25519 Proof-of-Possession request signatures, `±60s` clock-skew auto-resync, `(deviceId, nonce)` replay blocking, and 15-minute Ed25519-signed `APEX-LEASE-V1` entitlement leases (`<= 2h` hard offline grace cap).

---

## 2. Detailed Subsystem Audit

### A. SaaS Backend (`D:\MT5_Auto_Trader\backend`)

- **Application Bootstrap & Routing (`backend/src/app.ts`)**:
  - Health probes: `GET /health/live`, `GET /health/ready` (`SELECT 1` via `withLookupBootstrapContext`).
  - OpenAPI 3.1 specification endpoint: `GET /api/v1/openapi.json` (`backend/src/openapi/spec.ts`).
  - Mounted API v1 routers:
    - `/api/v1/auth` (`modules/auth/auth.routes.ts`, `auth.service.ts`, `auth.schemas.ts`)
    - `/api/v1/users` (`modules/users/users.routes.ts`)
    - `/api/v1/plans`, `/api/v1/subscriptions`, `/api/v1/payments`, `/api/v1/affiliate` (`modules/billing/*`, `modules/payments/*`, `modules/affiliate/*`)
    - `/api/v1/licenses` (`modules/licensing/*`)
    - `/api/v1/mt5` (`modules/mt5/*`)
    - `/api/v1/trading` (`modules/trading/*`)
    - `/api/v1/agent` (`modules/agent_gateway/*`)
    - `/api/v1/releases` & `/api/v1/bot` (`modules/releases/releases.routes.ts`)
    - `/api/v1/admin` (`modules/rbac/*`, `modules/billing/*`, `modules/licensing/*`, `modules/trading/*`, `modules/admin/*`)
- **Authentication, Authorization & Tenant Model (`modules/auth`, `middleware/auth_rbac.ts`, `middleware/csrf.ts`, `security/crypto.ts`)**:
  - Single-user tenant model (`users.id` UUIDv7). No multi-seat `organizations` table exists yet (not required for Customer-Owned MXV Account MVP; `users` + `user_roles` covers `USER`, `ADMIN`, `SUPER_ADMIN`).
  - Passwords hashed with OWASP Argon2id (`64 MiB`, `timeCost: 3`, `parallelism: 1`) plus constant-time dummy verification against user-enumeration timing side channels.
  - Mandatory `acceptRiskDisclosure: true` recorded on `user_profiles.risk_disclosure_accepted_at`.
  - Short-lived 15-minute Ed25519 access JWTs (`aud: 'web-api'`), `HttpOnly` SameSite refresh cookies with token-family reuse revocation, double-submit CSRF (`aurafx_csrf` + `X-CSRF-Token`), Google OAuth 2.0 PKCE (`desktop_auth_handoffs`), and AES-256-GCM encrypted TOTP 2FA (mandatory for `ADMIN` / `SUPER_ADMIN`).
- **License, Subscription, Billing, Entitlement & Device Management (`modules/billing`, `modules/entitlements`, `modules/licensing`)**:
  - Plans (`FREE`, `BASIC`, `PRO`) across `1 / 3 / 6 / 12` months in `VND` and `USD` (`amount_minor BIGINT`).
  - Payment provider adapters (`modules/payments/adapters.ts`): `STRIPE`, `PAYPAL`, `MOMO`, `VNPAY`, `SEPAY_VIETQR`, `SANDBOX_SIM` with raw-body webhook signature verification and underpayment quarantine (`QUARANTINED_MISMATCH`).
  - Affiliate ledger (`affiliate_credit_events`): non-withdrawable `15%` subscription duration credit (`AFFILIATE_CASH_WITHDRAWAL_PROHIBITED`).
  - Entitlement compilation (`entitlement.service.ts:recompileEntitlementsAndLicenseInsideTx`): compiles `entitlement_features` + `entitlements` into `subscription_entitlement_snapshots` (including flexible `compiled_features JSONB`), enforces zero-lag wall-clock expiry, and maintains a persistent primary `licenses` row (`APEX-XXXX-XXXX-XXXX`) across renewals.
  - Cryptographic device management (`licensing.service.ts`): Ed25519 SPKI public-key enrollment, concurrency-safe `fn_enforce_license_max_devices()` PostgreSQL trigger, `MAX_DEVICE_REPLACEMENTS_PER_MONTH = 5`, and refresh-token clone trap (`CLONE_SUSPECTED_TOKEN_REUSE`).
- **Execution Jobs & Agent Gateway (`modules/trading`, `modules/agent_gateway`)**:
  - 11-state execution job FSM enforced at the PostgreSQL trigger level (`0002_triggers_roles_and_rls.sql:fn_enforce_execution_job_guards`): `CREATED -> QUEUED -> DELIVERED -> ACKNOWLEDGED -> VALIDATING -> EXECUTING -> SUCCEEDED | FAILED | UNKNOWN` (plus `CANCELLED | EXPIRED`), where `EXECUTING -> UNKNOWN` sets `reconciliation_required = TRUE` and forbids automatic re-queueing.
  - Tightly coupled to `mt5_accounts` via `execution_jobs.mt5_account_id NOT NULL`.
- **Logging, Monitoring, Deployment & Configuration**:
  - Structured JSON logging (`common/logger.ts`) with `X-Request-Id` (`middleware/request_context.ts`) and secret scrubbing.
  - Hardened `docker-compose.yml` (`postgres:16.6-bookworm` & `redis:7.4-bookworm` isolated on `internal_data: { internal: true }`; `api` bound to `127.0.0.1:4000:4000`, non-root `USER node` in `backend/Dockerfile`), Railway support (`Dockerfile.railway`, `railway.toml`, `railway_bootstrap.ts`), GitHub Actions CI (`.github/workflows/ci.yml`), and automated `pg_dump`/`pg_restore` verification (`backend/scripts/backup_restore_verify.ts`).

---

### B. Customer-Side MT5 Execution Agent (`D:\MT5_Auto_Trader\agent` & Root `*.py`)

- **Agent Safety Wrapper (`agent/*.py`)**:
  - `agent/dpapi_store.py` (`DPAPICredentialVault`): Windows `CryptProtectData` encrypted local vault storing device Ed25519 private key, rotating device tokens, and cached lease; `sanitize_config_for_disk_or_cloud()` strips passwords/keys before any disk/cloud write.
  - `agent/lease_verifier.py` (`EntitlementLeaseVerifier`): Offline Ed25519 verification of `APEX-LEASE-V1`, capping offline grace at `MAX_OFFLINE_GRACE_SECONDS = 7200` (2 hours) and enforcing `PROTECT_EXISTING_POSITIONS_DO_NOT_FORCE_CLOSE` on cloud disconnect.
  - `agent/local_state.py` (`AgentLocalStateStore`): Thread-safe SQLite WAL (`PRAGMA synchronous=FULL`) journal persisting `order_intents`, `local_jobs`, `candle_locks`, and `event_outbox`.
  - `agent/risk_guard.py` (`IndependentRiskGuard`): Pre-trade circuit breaker checking kill-switch, lease validity, `UNCERTAIN` symbol lock, idempotency key deduplication, lot cap, max open positions, max total exposure lots, and daily/overall drawdown %.
  - `agent/cloud_client.py` (`SignedAgentCloudClient`, `AgentJobDispatcher`): Outbound TLS client + synchronous Cloud CAS job claim fence (`POST /api/v1/agent/jobs/:id/start`).
  - `agent/engine_adapter.py` (`SafeMT5OrderGateway`): Non-invasive `mt5.order_send` hook and 4-surface MT5 reconciler (`orders_get`, `positions_get`, `history_deals_get`, `history_orders_get`).
- **Legacy Core MT5 Desktop Bot (Root `*.py` & `installer_builder/*`)**:
  - `mt5_engine.py`, `gui_app.py`, `login_dialog.py`, `auth_license.py`, `main.py`, and C# installer (`installer_builder/SetupWizard.cs`, `Launcher.cs`, `package_installer.py`). Purely MT5/CFD/Prop-Firm specific; must remain 100% untouched.

---

### C. AI, Strategy & Backtesting Components (`D:\MT5_Auto_Trader\*.py`)

- **Indicators (`indicators.py`, 1,698 lines)**:
  - Vectorized EMA (`9/21/50/200`), RSI (`14`), MACD (`12/26/9`), ATR (`14`), ADX (`14`), Bollinger Bands (`20, 2.0`), 8/10/16-bar breakout channels, and VSA Money Flow (`bar_mf`, `mf_8`). Lines `150+` couple to FX pip sizing (`get_pip_size`, `sl_pips`, `tp_pips`).
- **AI Engine (`ai_learner.py`, 1,989 lines)**:
  - 18-dimensional feature vector (`FEATURE_NAMES_18D`), LightGBM ensemble (`ai_lgbm_model.txt`) + PyTorch `QuantSelfAttentionNet` (`ai_pytorch_net.pt`, dual-head `win_logit` & `r_pred`), and mutable online state (`ai_memory.json`, `ai_training_buffer.npz`).
  - **Gap vs. Commodity Spec**: Self-mutates local state and directly gates/scores live trades without immutable PostgreSQL model registry, dataset lineage, or walk-forward approval gating. Cannot be reused as-is for Commodity MVP.
- **Backtest Engine (`backtest_engine.py`, 3,142 lines) & News Filter (`news_filter.py`, 445 lines)**:
  - Uses MT5 IPC history or Yahoo Finance (`query1.finance.yahoo.com`) fallback (`YAHOO_SYMBOL_MAP`), Forex pip/lot math, and `faireconomy.media` JSON calendar. Lacks futures contract multiplier (`100 oz` vs `1,000 oz`), tick value (`$0.50` vs `$5.00`), MXV `120%` margin modeling, exchange session gaps, and `FND` contract rollover.

---

### D. Database (`PostgreSQL 16.6`)

- **41 Verified Canonical Tables** across 7 domains (`A` Identity: 9, `B` Billing: 12, `C` Entitlements: 3, `D` Licensing/Devices: 6, `E` MT5 Agent/Accounts: 5, `F` Execution Jobs: 2, `G` Audit/Admin/Releases: 4).
- **31 Shared SaaS tables** are directly reusable; **10 FX-specific tables** (`agents`, `mt5_accounts`, `trading_configurations`, `agent_heartbeats`, `agent_events`, `execution_jobs`, `execution_job_events`, plus FX-bound columns/rows) remain FX-only while **30 additive `commodity_*` tables** are proposed in `TASK00_DATABASE_ASSESSMENT.md`.

---

### E. Web Frontend (`C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web`)

- **Stack**: React 19 + TypeScript + Vite + TailwindCSS v4 (`src/saas_types.ts`, `src/context/AuthContext.tsx`, `src/pages/LandingPage.tsx`, `src/pages/DashboardPage.tsx`, `src/pages/GoogleAuthFlowPage.tsx`, `src/components/AdminConsolePanel.tsx`, `AuthModal.tsx`, `EquityChart.tsx`, `Navbar.tsx`).
- **Reusable Shell**: Login/register with mandatory risk disclosure, TOTP 2FA, Google OAuth, plan checkout (`VND`/`USD`), affiliate extension dashboard, cryptographic device enrollment/revocation list, and Admin Console.
- **FX-Coupled Surface**: `DashboardPage.tsx` currently binds to `SaasMt5Account` (`mt5Accounts`) and `SaasExecutionJob` (`tradingJobs`). Commodity UI should be added as an isolated feature-flagged workspace (`src/commodity/*`).

---

## 3. Baseline Test Suite Execution Report (`2026-12-23`)

*(Live baseline verification executed safely in read-only mode against isolated test targets — zero production trades, zero source modifications)*:

- **Git Working Tree Pre-Audit Status**: `CLEAN` (`0` modified tracked files in `D:\MT5_Auto_Trader`).
- **Backend TypeScript Compiler Check (`cd backend && npm run typecheck`)**: **`PASS` (`0` errors)**.
- **Frontend TypeScript Compiler Check (`cd fx-bot-web && npx tsc --noEmit`)**: **`PASS` (`0` errors)**.
- **Preserved Core Python FX Engine Bytecode Verification (`python -B -m py_compile config.py indicators.py ai_learner.py backtest_engine.py news_filter.py mt5_engine.py`)**: **`PASS` (`EXIT 0`)**.
- **Python Customer-Side Agent Safety Suite (`python -B -m unittest discover -s tests -p "test_agent_safety.py" -v`)**: **`PASS` (`8 / 8` tests passed in `6.051s`, 100% mocked MT5, zero real trades)**.
- **Backend PostgreSQL 16.6 Integration, RLS & Security Suite (`cd backend && npm test`)**: **`PASS` (`8 / 8` test files passed, `72 / 72` tests passed in `104.39s` against live PostgreSQL 16.6 with `ENABLE + FORCE ROW LEVEL SECURITY`)**.
  - `tests/railway_bootstrap.test.ts`: `2 / 2` PASS (`19.58s`)
  - `tests/billing_payments.test.ts`: `14 / 14` PASS (`10.49s`)
  - `tests/licensing_agent_jobs.test.ts`: `9 / 9` PASS (`8.78s`)
  - `tests/db_foundation.test.ts`: `17 / 17` PASS (`9.81s`)
  - `tests/admin_dashboard.test.ts`: `6 / 6` PASS (`8.07s`)
  - `tests/auth_rbac.test.ts`: `11 / 11` PASS (`8.39s`)
  - `tests/reliability_suite.test.ts`: `4 / 4` PASS (`6.73s`)
  - `tests/security_suite.test.ts`: `9 / 9` PASS (`8.82s`)
