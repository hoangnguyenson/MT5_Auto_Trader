# TECHNICAL DEBT & MIGRATION RISKS (`TECHNICAL_DEBT.md`)

- **Document ID**: `AUDIT-04`
- **Task**: `TASK 01 — Existing Project Audit` (Phase 0)
- **Date**: `2026-12-11`

---

## 1. Architectural & Structural Debt

| ID | Area | Current Implementation | Impact on Commercial SaaS | Planned Resolution |
|---|---|---|---|---|
| `TD-01` | **Split Local Directories Without Shared Contracts** | Python Desktop Tool lives in `d:\MT5_Auto_Trader`; Web Portal lives separately in `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web` with a hardcoded path bridge (`server/app.ts:267`). | API payloads (`/api/v1/bot/app-ping`, entitlements, error codes) are duplicated manually between `auth_license.py` and `server/app.ts` with no OpenAPI schema or contract tests. | Keep Python Engine in `d:\MT5_Auto_Trader\`, build the authoritative versioned SaaS Backend in `d:\MT5_Auto_Trader\backend\` with OpenAPI/Zod schemas, and point `fx-bot-web` to it (`TASK 02, 04–10`). |
| `TD-02` | **Monolithic Files (`>2,000–4,600` LOC)** | `gui_app.py` (`4,600` LOC), `mt5_engine.py` (`4,421` LOC), `backtest_engine.py` (`3,142` LOC), `server/app.ts` (`2,073` LOC), `DashboardPage.tsx` (`~1,680` LOC). | High cognitive load and regression risk if trading strategy code is edited directly while adding cloud agent features. | **Do not rewrite `mt5_engine.py` or `gui_app.py`**. Introduce a clean adapter layer (`agent/`) alongside `mt5_engine.py`, and build `backend/` using modular domain packages (`auth`, `users`, `billing`, `payments`, `licensing`, `agents`, `jobs`, `admin`). |
| `TD-03` | **JSON File Persistence on Serverless (`db.ts`)** | Entire multi-tenant state (`users`, `mt5Bindings`, `transactions`, `depositOrders`, `vouchers`, `trialDevices`, `appHeartbeats`) read/written as one JSON blob in `/tmp` on Vercel. | Data loss on every serverless cold start, `O(N)` full-file rewrites on every heartbeat ping, race conditions on concurrent requests, zero foreign-key integrity. | Replace with **PostgreSQL 16** relational schema, composite tenant foreign keys, Row-Level Security (RLS), and indexed heartbeat/job tables (`TASK 03`). |
| `TD-04` | **Hardcoded USD-Only Plan Catalog & Static FX Rate** | `PLANS` hardcoded in `server/db.ts:126-461` (`priceUsd` floats); VND calculated via `BRAND.fxRateVndPerUsd = 25850` (`brand.ts:11`); fixed-duration only. | Cannot adjust pricing without code redeploy, mixes VND checkout amounts with unverified FX conversion, lacks recurring subscription lifecycle (`PAST_DUE`, `CANCELLED`, `GRACE_PERIOD`, `REFUNDED`). | Move catalog to database (`plans`, `plan_prices` per currency `VND`/`USD` in integer minor units, `entitlements`) + Provider-Independent Payment Adapter (`TASK 03, 06, 07`). |
| `TD-05` | **Strategy Naming Drift Between Web & Desktop** | `server/db.ts:185, 320-327` lists strategy codes `MULTI_EMA_RIBBON`, `LIQUIDITY_BREAKOUT`, `BOLLINGER_MEAN_REV`, `SMC_ICT_LIQUIDITY`, `VSA_PRICE_ACTION`, whereas `config.py:20-28` actually defines `AI_SUPER_SYNTHESIS`, `TREND_PULLBACK_EMA`, `SCALP_EMA_RIBBON_M5`, `TURBO_MULTI_WAVE_SCALPER`, `VOLATILITY_BREAKOUT`, `MICRO_BREAKOUT_M1_M5`, `BB_RSI_SNIPER_SCALP`. | Desktop currently ignores the server's `entitlements.strategies` list and instead hardcodes tier rules inside `auth_license.py:561-710` (`get_feature_access_matrix`). | Canonicalize strategy identifiers in the `entitlements` database catalog to match `config.py:STRATEGY_METHODS` 1-to-1 and enforce entitlements server-side (`TASK 02, 03, 06, 08`). |

---

## 2. Testing, Observability & Operational Debt

| ID | Gap | Current Reality | Required Standard |
|---|---|---|---|
| `TD-06` | **Zero Automated Tests** | `0` pytest tests in `d:\MT5_Auto_Trader`; `0` Vitest/Jest tests in `fx-bot-web`. | Unit, integration, real PostgreSQL 16 migration/RLS tests, mocked MT5 execution safety tests, and security/IDOR/webhook replay tests across `TASK 03–13`. |
| `TD-07` | **No Durable Background Worker or Job Queue** | Desktop uses in-process `QTimer`/`QThread`; Web has zero background workers (cannot sweep expired subscriptions, retry failed recurring charges, process async webhooks, or expire timed-out agent jobs). | Durable PostgreSQL/Redis-backed background worker for subscription expiry sweeps, grace-period notifications, webhook reconciliation, and job timeout sweeps (`TASK 02, 06, 09, 12`). |
| `TD-08` | **Desktop App Writes Runtime State Into Program Directory** | `BASE_DIR` is used for `bot_config.json`, `auth_session.json`, `ai_memory.json`, `market_cache.pkl`, `live_trading_audit.log` (`main.py:23-32`, `config.py:11-16`). Works under `%LOCALAPPDATA%\Programs\ApexSniperVIP`, but mixes immutable code/binaries with mutable user data during Agent self-updates. | Separate immutable application/code payload from `%LOCALAPPDATA%\ApexSniperVIP\data\` (SQLite execution state, DPAPI-encrypted session, logs) so Agent updates never overwrite customer state (`TASK 02, 10`). |
| `TD-09` | **Unstructured Logging & Zero Alerting** | Web uses ad-hoc errors with no structured JSON logger, request correlation IDs, or Sentry/alerting; Desktop truncates a local text file (`live_trading_audit.log`). | Structured JSON logging with secret redaction, `X-Request-Id` correlation, immutable `audit_logs` in PostgreSQL, and health/error alerting (`TASK 03–12`). |
| `TD-10` | **Custom Raw TLS Socket SMTP Client** | `server/mail_oauth.ts:114-241` implements a hand-rolled SMTP state machine over `tls.connect` with no connection pooling, queue, bounce handling, or DKIM/SPF domain sender alignment when using personal Gmail. | Abstract transactional email behind a Notification Service supporting verified-domain transactional providers (Resend / SES / Postmark / standard `nodemailer` SMTP fallback) via durable background retries (`TASK 02, 04, 12`). |

---

## 3. Safe Migration Constraints (Do-Not-Break List)

1. **Preserve All 11 Existing Python Modules & Quantitative Logic**:
   - Do **not** alter indicator math (`indicators.py`), 18D feature vectors (`ai_learner.py`), backtest simulation rules (`backtest_engine.py`), or Prop Firm thresholds (`config.py`) during SaaS backend tasks.
2. **Respect Windows User-Session Requirement for MT5 IPC**:
   - `MetaTrader5` Python IPC requires running in the **same interactive Windows user session** as `terminal64.exe`. Do **not** blindly convert the Python trading tool into a Session-0 Windows Service without verifying IPC session isolation; prefer an interactive user-session Agent (Tray/GUI + `HKCU\...\Run` / Scheduled Task on user logon) (`TASK 02` evaluation).
3. **Never Auto-Close Live Customer Positions on Cloud Disconnect or Subscription Expiry**:
   - Losing cloud internet connectivity or reaching subscription expiry must **immediately halt new trade generation / new order submission**, while leaving existing broker-side SL/TP intact (or following an explicit customer-configured shutdown policy) so customers never suffer forced market-close losses during temporary network outages.
