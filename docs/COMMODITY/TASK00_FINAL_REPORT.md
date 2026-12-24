# TASK 00 — FINAL REPORT (`Auto Commodity Trader` — Silver-First MXV Platform)

- **Date**: `2026-12-23`
- **Task**: `TASK 00 — Existing AutoTrade FX Project Audit & Reusability Assessment`
- **Mode**: **100% READ-ONLY AUDIT** (`0` existing source, schema, migration, test, or config files modified)
- **Audited Paths**:
  - `D:\MT5_Auto_Trader` (`backend/`, `agent/`, `tests/`, `docs/`, root `*.py`)
  - `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web` *(production React 19 SPA)*
- **Deliverables Created (`6 / 6`)**:
  1. `D:\MT5_Auto_Trader\docs\COMMODITY\TASK00_EXISTING_PROJECT_AUDIT.md`
  2. `D:\MT5_Auto_Trader\docs\COMMODITY\TASK00_REUSABILITY_MATRIX.md`
  3. `D:\MT5_Auto_Trader\docs\COMMODITY\TASK00_DATABASE_ASSESSMENT.md`
  4. `D:\MT5_Auto_Trader\docs\COMMODITY\TASK00_API_FEASIBILITY.md`
  5. `D:\MT5_Auto_Trader\docs\COMMODITY\TASK00_PROPOSED_ARCHITECTURE.md`
  6. `D:\MT5_Auto_Trader\docs\COMMODITY\TASK00_FINAL_REPORT.md`

---

## 1. Direct Answers to Mandatory `TASK 00` Questions

### 1.1 What can be reused immediately (`REUSE AS-IS`)?
1. **PostgreSQL 16.6 5-Role Least-Privilege & `FORCE RLS` Transaction Engine** (`backend/src/db/client.ts`: `withTenantContext`, `withLookupBootstrapContext`, `withPrivilegedContext`).
2. **Identity, Authentication, Session & MFA Infrastructure** (`backend/src/modules/auth/*`, `users/*`, `db/schema/identity.ts`: Argon2id hashing, mandatory `acceptRiskDisclosure`, email verification, password reset, AES-256-GCM TOTP 2FA, Google OAuth 2.0 PKCE, `HttpOnly` refresh family rotation, and `desktop_auth_handoffs`).
3. **Tamper-Evident SHA-256 Hash-Chained Audit Ledger & Notifications** (`backend/src/db/audit.ts`, `db/schema/audit.ts`, `0002_triggers_roles_and_rls.sql`: advisory-locked `audit_logs`, `admin_actions`, `notifications`, and recursive JSONB secret redaction trigger `fn_redact_sensitive_jsonb`).
4. **Cryptographic License & Device Enrollment Tables** (`db/schema/licensing.ts`: `licenses`, `license_events`, `devices`, `device_sessions`, `license_activations`, `device_events` with `fn_enforce_license_max_devices()` concurrency-safe PostgreSQL trigger).

### 1.2 What requires modification (`REUSE WITH MODIFICATIONS` — Strictly Additive / Backward-Compatible)?
1. **SaaS Backend Stack Alignment**: Keep the existing **Node.js 22 + TypeScript + Express + Drizzle** backend (`D:\MT5_Auto_Trader\backend`) rather than rewriting in FastAPI; mount new `/api/v1/commodity` and `/api/v1/commodity-agent` routers behind feature flag `COMMODITY_DOMAIN_ENABLED=false`.
2. **RBAC, Plans & Entitlements Catalog**:
   - Seed Commodity RBAC permissions (`permissions`, `role_permissions`) and Commodity/Bundle SKUs (`plans`, `plan_prices`).
   - Add Commodity feature keys (`commodity_enabled`, `commodity_allow_demo`, `commodity_allow_live`, `commodity_max_accounts`, `commodity_allowed_capital_tiers`) into `entitlement_features` — `entitlement.service.ts#L145-L166` already compiles arbitrary features dynamically into `subscription_entitlement_snapshots.compiled_features` (`JSONB`).
3. **Device JWT Audience & Signed Lease Claims (`backend/src/security/crypto.ts`)**:
   - Extend `DeviceAccessJwtClaims` (`crypto.ts#L191-L369`) to permit `aud: 'commodity-agent'` on `/api/v1/commodity-agent/*` routes while keeping `aud: 'mt5-agent'` strictly enforced on `/api/v1/agent/*`.
   - Include an optional `commodity?: CommodityLeaseClaims` block inside `EntitlementLeasePayload` (`crypto.ts#L204-L228`).
4. **Python Customer-Side Agent Security Primitives (`agent/*.py` -> `commodity_agent/app/security & sync`)**:
   - Adapt `DPAPICredentialVault` (`dpapi_store.py`) with separate vault file & entropy to store device Ed25519 keys AND local CQG/member credentials (`ZERO` cloud secret custody).
   - Adapt `SignedAgentCloudClient` (`cloud_client.py`), `EntitlementLeaseVerifier` (`lease_verifier.py`), and SQLite WAL journal (`local_state.py`) for integer futures lots, `cl_order_id <= 64B`, and 9-state futures order lifecycle.
5. **Pure Vectorized Indicator Math (`indicators.py#L45-L147`) & React 19 Web Shell (`fx-bot-web`)**:
   - Extract pure `pandas`/`numpy` EMA, RSI, MACD, ATR, ADX, Bollinger, and VSA Money Flow functions into `commodity_quant/features/` converted from Forex pips to **futures contract ticks (`0.005 USD/oz` for Silver)**.
   - Add a feature-flagged Commodity & Silver workspace (`fx-bot-web/src/commodity/*`) reusing `AuthContext.tsx` and `AdminConsolePanel.tsx`.

### 1.3 What must be built new (`BUILD NEW`)?
1. **Trading Connector Abstraction & Adapters (`commodity_agent/app/connectors/`)**:
   - Capability-declaring `TradingConnector` interface + `PaperSimConnector` (MVP default supporting Silver Nano `SI5CO`, Silver Micro `SIL`, Mini Ags `XC`/`XB`), `CqgWebApiConnector` (`wss://` + compiled `.proto`, gated behind Gate A/D), and `MemberGatewayConnector`.
2. **Dual-Layer Commodity Risk Engine with Silver-First 3-Tier Capital Routing (`commodity_agent/app/risk/` & `backend/src/modules/commodity/risk_tiers/`)**:
   - **Tier 1 (`< 200,000,000 VND`)**: Hard-locked to **Silver Nano (`SI5CO` — ACM, 100 troy oz, `$0.50/tick`, cash-settled)** ONLY. Blocks `SIL` and all larger contracts.
   - **Tier 2 (`200,000,000 – 500,000,000 VND`)**: Unlocks **Silver Micro (`SIL` — COMEX, 1,000 troy oz, `$5.00/tick`)** and **Mini Agriculture (`XC` Mini Corn, `XB` Mini Soybean — CBOT, 1,000 bushels)**, protected by a **Dynamic Margin Down-Shift Guard** that shifts Silver signals into `2–5 lots of SI5CO` (`200–500 oz`) whenever `SIL` initial margin (`120%` MXV rule) exceeds safe margin utilization (`e.g. > 35%` equity) or approaches COMEX First Notice Day (`FND`).
   - **Tier 3 (`> 500,000,000 VND`)**: **Bespoke Advisory Mode** requiring a signed, versioned `commodity_advisory_profiles` mandate configured by an authorized advisor and acknowledged by the customer.
   - Plus futures-mandatory controls: live MXV `120%` initial/maintenance margin check, stale market-data check, session & pre-`FND` mandatory close cutoff, price-band/fat-finger check, `UNKNOWN` timeout lock (zero blind retry), and Kill-Switch / Emergency Close reconciliation.
3. **Commodity Market Data & Session/Rollover Engine (`commodity_quant/market_data/`)**:
   - Versioned `NormalizedInstrumentSpec`, `NormalizedQuote`, `NormalizedBar` (`Decimal`-only, UTC timestamps + exchange session/holiday calendars for ACM/COMEX/CBOT, duplicate/gap/stale quality flags, and zero synthetic gap-filling).
4. **Silver Futures Baseline Strategy, Walk-Forward Backtester & Governed AI Regime Engine (`commodity_quant/`)**:
   - Tick/multiplier/commission/slippage/session/`FND`-rollover-aware Silver futures backtester (`SI5CO` & `SIL`) + Level 1–2 Read-Only Regime Detection (`TREND` / `RANGE` / `HIGH_VOL_SHOCK`) with immutable artifact SHA-256 lineage and zero autonomous live deployment.

### 1.4 What must remain FX-only (`DO NOT REUSE`)?
- Backend FX tables & services: `mt5_accounts`, `trading_configurations`, `agents`, `agent_heartbeats`, `agent_events`, `execution_jobs`, `execution_job_events`, `backend/src/modules/mt5/*`, `modules/trading/*`, `modules/agent_gateway/*`.
- Python MT5 & CFD modules: `mt5_engine.py`, `agent/engine_adapter.py` (`SafeMT5OrderGateway`), `config.py` (`PROP_FIRM_PROFILES`), `backtest_engine.py` (MT5/Yahoo Finance CFD pip engine), `ai_learner.py` (self-mutating online `ai_memory.json`), `gui_app.py`, `login_dialog.py`, `auth_license.py`, `main.py`, and `installer_builder/*`.

### 1.5 What is the safest connector architecture?
- A **Customer-Side Outbound Connector Architecture** inside `commodity_agent` implementing an explicit `ConnectorCapabilities` contract:
  1. Customer broker credentials stay encrypted inside the local Windows DPAPI vault (`CryptProtectData`) and connect directly from the customer's Windows PC/VPS to the member-approved CQG WebAPI (`wss://`) or Member Gateway.
  2. Default runtime is **`PaperSimConnector`** (`paper_mode_only = true`); live order routing requires both local capability verification and an Ed25519-signed server feature flag (`Gate D`).
  3. Any network timeout after order transmission transitions to **`UNKNOWN`** and runs deterministic broker reconciliation (`cl_order_id` + `TradeSubscription` open orders & fills snapshot) before any retry decision.

### 1.6 What database changes will be needed?
- **Zero destructive changes** to any of the `41` existing tables (noting that `public.orders` already exists for SaaS billing, so Commodity orders MUST be `public.commodity_orders`).
- Add **30 new `commodity_*` tables** (`commodity_brokers`, `commodity_instruments`, `commodity_contract_specs`, `commodity_trading_sessions`, `commodity_capital_tier_policies`, `commodity_accounts`, `commodity_advisory_profiles`, `commodity_risk_profiles`, `commodity_orders`, `commodity_fills`, `commodity_positions`, `commodity_execution_events`, `commodity_idempotency_keys`, `commodity_execution_jobs`, `commodity_agent_releases`, etc.) via additive migrations `0003` and `0004` (with tested `down/` rollbacks), all governed by PostgreSQL 16 `ENABLE + FORCE ROW LEVEL SECURITY`, `NUMERIC` financial precision, append-only ledger triggers, and tenant-scoped market-data redistribution guards.

### 1.7 What API access is missing (`BLOCKED / NEEDS CONFIRMATION` for Production)?
1. **MXV Trading Member Written Approval & Sponsorship**: Confirmation of which MXV Trading Member sponsors third-party customer-side automated routing, whether via **CQG WebAPI** or a **Member API**, and whether customers must sign an Algorithmic Trading Addendum.
2. **CQG ISV / Sandbox Onboarding**: Official `client_app_id`, current `.proto` schema package, demo trader credentials, concurrent-session rules (Agent + CQG Mobile simultaneously), and conformance test checklist.
3. **ACM (`SI5CO`) vs COMEX (`SIL`) Live Metadata**: Confirmation of exact CQG WebAPI symbol resolution, supported order types (`STOP` / `LIMIT` / `MARKET`), live `VND` vs `USD` balance/margin reporting (including MXV's `120%` margin multiplier), and MXV pre-`FND` mandatory liquidation cutoffs.

### 1.8 What legal/data questions block production (`Gates B, C, D, E`)?
1. **Decree 302/2026/NĐ-CP Legal Review (Effective `15/09/2026`)**: Formal review by Vietnamese legal counsel confirming the boundary between pure SaaS software licensing (customer-owned account, customer-side execution, zero fund custody) vs. regulated commodity brokerage, investment advisory, or discretionary account management (`ủy thác`).
2. **Tier 3 (`> 500M VND`) Bespoke Advisory Governance**: Legal confirmation of who signs/delivers custom product advisory (e.g., licensed specialist at a partnered MXV Trading Member vs. software configuration template acknowledged by the customer).
3. **CME Group (COMEX/CBOT) & ACM Market Data Licensing**: Written confirmation of Non-Display / Automated Trading rights for customer-side indicator computation, historical bar caching for backtesting, and AI regime-model evaluation, plus strict enforcement of zero cross-tenant market-feed sharing.

### 1.9 What should `TASK 01` do next?
- Execute **`TASK 01 — Architecture & Technical Specification`** (still zero production connector code and zero FX modifications):
  1. Lock the formal API contracts (`/api/v1/commodity/*` & `/api/v1/commodity-agent/*`), Ed25519 lease extension schema, and signed Risk/Tier Policy JSON schema.
  2. Specify the exact deterministic math of the **Silver-First 3-Tier Capital Router** (`< 200M SI5CO Nano` / `200–500M SIL Micro + Dynamic Nano Down-Shift + XC/XB Mini Ags` / `> 500M Signed Bespoke Advisory`), Hysteresis thresholds, MXV `120%` margin guard, and Pre-`FND` cutoff state machine.
  3. Finalize the `TradingConnector` Python interface, `PaperSimConnector` specification for `SI5CO` & `SIL`, and 9-state order reconciliation FSM so `TASK 02` (Additive Migrations) and `TASK 04` (Commodity Agent Framework) can proceed immediately without waiting on external CQG production credentials.

---

## 2. Baseline Verification Summary (`TASK 00` Read-Only Run)

| Verification Target | Command Executed | Result |
|---|---|---|
| Git Working Tree Integrity (Pre-Audit) | `git -C "D:\MT5_Auto_Trader" status --short` | **`CLEAN` (`0` modified existing files)** |
| Backend TypeScript Strict Check | `cd backend && npm run typecheck` | **`PASS` (`0` errors)** |
| Frontend React 19 TypeScript Check | `cd fx-bot-web && npx tsc --noEmit` | **`PASS` (`0` errors)** |
| Core Python FX Strategy Bytecode Check | `python -B -m py_compile config.py indicators.py ai_learner.py backtest_engine.py news_filter.py mt5_engine.py` | **`PASS` (`EXIT 0`)** |
| Python Mocked-MT5 Agent Safety Suite | `python -B -m unittest discover -s tests -p "test_agent_safety.py" -v` | **`PASS` (`8 / 8` tests in `6.051s`)** |
| Backend PostgreSQL 16.6 `FORCE RLS` & Security Suite | `cd backend && npm test` | **`PASS` (`8 / 8` test files, `72 / 72` tests in `104.39s`)** |

*(Minor Dev-Tooling Observation Noted During Audit: `backend/scripts/ensure_local_pg16.ts#L114-L121` places `pg16.log` inside `.pgdata-pg16` and invokes `spawnSync(pg_ctl)`, which can trigger a 30s Windows `pg16.log` fsync sharing-violation retry on cold start; starting `pg_ctl` with `-l` outside `PG_DATA_DIR` starts PostgreSQL 16.6 in `< 2s`. No existing file was modified per `TASK 00` read-only rule.)*

---

## 3. Concise Risk Register

| ID | Risk | Severity | Mitigation Built Into Architecture |
|---|---|---|---|
| **R-01** | `SIL` (Micro Silver, `1,000 oz`) margin spikes (`150M–220M VND/lot`) wipe out `< 200M` or `200–300M VND` accounts | **CRITICAL** | Hard-block `SIL` below `200M VND` (`SI5CO` 100 oz ONLY); enforce **Dynamic Nano Down-Shift** (`SIL -> 2–5 lots SI5CO`) whenever single-lot `SIL` margin exceeds `35%` equity. |
| **R-02** | Holding COMEX `SIL` or CBOT `XC`/`XB` past MXV mandatory pre-`FND` cutoff triggers forced broker liquidation/penalties | **CRITICAL** | Versioned `mandatory_close_at` in `commodity_contract_specs`; Local Risk Guard blocks new entries `N` hours before cutoff and alerts/executes user-approved rollover/close. |
| **R-03** | Duplicate futures orders on network timeout / WebSocket drop | **HIGH** | Pre-send SQLite WAL `OrderIntent` + `cl_order_id <= 64B` + `UNKNOWN` state latch (`reconciliation_required = true`, zero auto-retry before broker snapshot scan). |
| **R-04** | Cross-domain regression breaking live MT5/Forex customers | **HIGH** | 0% modification to `mt5_accounts`, `execution_jobs`, `mt5_engine.py`, or `agent/*.py`; separate `commodity_*` tables, separate Windows Agent process, and `COMMODITY_DOMAIN_ENABLED=false` default flag. |
| **R-05** | Unlicensed CME/ACM market-data redistribution across SaaS tenants | **HIGH** | Market data consumed locally per customer Agent; `commodity_market_bars` enforces `TENANT_PRIVATE` `FORCE RLS` policy; zero cross-tenant feed sharing. |
| **R-06** | Regulatory classification risk under Decree `302/2026/NĐ-CP` (especially Tier 3 `> 500M` advisory & auto-execution) | **HIGH** | Strictly zero fund custody; paper/demo default; Tier 3 requires explicit advisor + customer signed approval; production gated on Vietnamese counsel + MXV Member written sign-off (`Gate C` & `Gate D`). |

---

## 4. Recommended Implementation Sequence & Next Action

1. **Parallel Track A (Business / Legal — Week 1)**: Send the verification questionnaire in `TASK00_API_FEASIBILITY.md` Section 5 to your target **MXV Trading Member**, **CQG API Desk**, and **Vietnamese Legal Counsel** to unlock `Gates A, B, C`.
2. **Parallel Track B (Engineering — Completely Unblocked via `PaperSimConnector`)**:
   - **`TASK 01`**: Formalize Technical Specification, Silver 3-Tier Capital Routing math, and API/Connector contracts.
   - **`TASK 02`**: Implement additive PostgreSQL 16 migrations (`0003` & `0004`) + RLS/rollback tests while keeping all `72/72` FX tests green.
   - **`TASK 03` & `TASK 04`**: Build `Commodity Agent` framework (DPAPI vault, Ed25519 lease/policy verifier, SQLite WAL journal, `PaperSimConnector`, and gated `CqgWebApiConnector` spike).
   - **`TASK 05` – `TASK 07`**: Build Silver (`SI5CO` / `SIL`) Market Data normalizer, Dual-Layer Risk Engine (3-Tier Capital + Dynamic Nano Down-Shift + `FND` guard), Silver Baseline Strategy, Walk-Forward Backtester, and Read-Only Regime AI evaluator.
   - **`TASK 08` – `TASK 09`**: Integrate React 19 Commodity Workspace (`fx-bot-web`), run failure/chaos simulations, security audit, and paper pilot.
