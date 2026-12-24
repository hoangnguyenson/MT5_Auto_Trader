# AUTO COMMODITY TRADER — TECHNICAL ARCHITECTURE SPECIFICATION (`ARCHITECTURE.md`)

- **Version**: `1.0.0` (`TASK 01` Deliverable)
- **Date**: `2026-12-23`
- **Market Focus**: **Vietnamese Commodity Derivatives (MXV Ecosystem) — Silver-First (`SI5CO` Nano & `SIL` Micro) with 3-Tier Capital Routing**

---

## 1. Architectural Principles & Non-Negotiable Invariants

1. **100% FX/MT5 Isolation**: Zero modification to existing MT5 trading code (`mt5_engine.py`, `agent/*.py`, `backend/src/modules/{mt5,trading,agent_gateway}`, or the 10 FX-specific database tables). All Commodity endpoints and UI surfaces sit behind feature flag `COMMODITY_DOMAIN_ENABLED` (default `false`).
2. **Customer-Owned Account & Customer-Side Execution**: Customers open and fund their own accounts directly with licensed MXV Trading Members. The platform never holds customer funds or margin.
3. **Zero Cloud Custody of Broker Secrets**: Broker credentials (`CQG` / `MXV Member API`) are encrypted exclusively on the customer's Windows PC/VPS using **Windows DPAPI (`CryptProtectData`)**. Cloud tables store zero password/secret columns, and PostgreSQL triggers recursively redact sensitive JSONB keys.
4. **Paper/Demo Default & Explicit Compliance Gates**: Paper simulation (`PaperSimConnector`) is the default execution mode. Live order routing requires verified broker API capability (`Gate A`), data license (`Gate B`), legal sign-off (`Gate C`), conformance/member approval (`Gate D`), and an Ed25519-signed `liveTradingApproved: true` policy flag.
5. **Silver-First 3-Tier Capital Suitability Guard**:
   - **Tier 1 (`< 200,000,000 VND`)**: Hard-restricted to **Silver Nano (`SI5CO` — ACM, 100 troy oz, `$0.50/tick`, cash-settled)**.
   - **Tier 2 (`200,000,000 – 500,000,000 VND`)**: Permits **Silver Micro (`SIL` — COMEX, 1,000 troy oz, `$5.00/tick`)** and **Mini Agriculture (`XC` Mini Corn, `XB` Mini Soybean — CBOT, 1,000 bushels)**, with **Dynamic Silver Nano Down-Shift** (`1 lot SIL -> 2–5 lots SI5CO`) whenever single-lot `SIL` MXV `120%` initial margin exceeds `max_single_contract_margin_pct` (`35%` default) or approaches COMEX First Notice Day (`FND`).
   - **Tier 3 (`> 500,000,000 VND`)**: **Bespoke Advisory Mode**, requiring an advisor-configured, customer-acknowledged, checksum-verified `commodity_advisory_profiles` mandate.
6. **Idempotent Execution & Zero Blind Retries**: Every order intent is journaled to local SQLite WAL (`synchronous=FULL`) with a deterministic `cl_order_id` (`<= 64 bytes`) before network transmission. Any timeout enters `UNKNOWN` (`reconciliation_required = true`) and reconciles open orders and fills before deciding next steps.
7. **Governed AI**: AI operates strictly at Level 1–2 (deterministic Silver features + read-only Market Regime Detection) in MVP. AI can never bypass the Risk Engine or auto-deploy models to live accounts.

---

## 2. Logical & Physical Stack Alignment

| Layer | Technology Stack | Repository Location | Reuse Strategy |
|---|---|---|---|
| **Web Dashboard** | React 19 + TypeScript + Vite + TailwindCSS v4 | `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web\src\commodity\*` | Reuses `AuthContext`, MFA, Checkout, Devices & Admin Console; adds isolated Commodity & Silver Advisory UI. |
| **Shared SaaS Backend** | Node.js 22 + TypeScript + Express 4.21 + Drizzle ORM + Zod | `D:\MT5_Auto_Trader\backend\src\modules\{commodity,commodity_agent_gateway}\*` | Reuses 5-Role PostgreSQL 16 `FORCE RLS`, Argon2id Auth, Billing/Payments, Ed25519 Licensing, and SHA-256 Audit Chain. |
| **Database** | PostgreSQL 16.6 (`pgcrypto`, UUIDv7, `NUMERIC` precision) | `D:\MT5_Auto_Trader\backend\src\db\schema\commodity.ts` + `migrations\0003..0004` | Reuses 31 shared SaaS tables; adds 24+ additive `commodity_*` tables with `ENABLE + FORCE RLS`. |
| **Customer-Side Agent** | Python 3.11 + Windows DPAPI + `cryptography` Ed25519 + SQLite WAL | `D:\MT5_Auto_Trader\commodity_agent\*` | Adapts proven DPAPI/Ed25519/WAL safety architecture into an independent Windows agent process with `TradingConnector` plugins. |
| **Quant, Backtest & AI** | Python 3.11 + `Decimal` + `numpy` + `pandas` | `D:\MT5_Auto_Trader\commodity_quant\*` | Tick-exact Silver futures indicator pipeline, `FND`-rollover walk-forward backtester, and governed read-only Regime Classifier. |

---

## 3. Dual-Layer Risk Control Matrix

| Control Dimension | Layer 1: Cloud SaaS Risk Policy (`Node.js + PostgreSQL 16`) | Layer 2: Local Agent Risk Guard (`Python Windows/VPS Agent`) |
|---|---|---|
| **Entitlement & License** | Compiles `commodity_*` plan features into Ed25519-signed `APEX-LEASE-V1` (`15m` TTL, `<= 2h` offline cap). | Verifies Ed25519 signature & `deviceId`; blocks new entries immediately upon expiry/revocation (`DRAIN_AND_PROTECT`). |
| **3-Tier Capital Routing** | Classifies `equity_vnd` into `<200M` / `200-500M` / `>500M` with `±10M` hysteresis and signs `APEX-CMDTY-POLICY-V1`. | Re-verifies live broker `equity_vnd` & `effective_initial_margin_vnd` right before `place_order()`; executes Dynamic Nano Down-Shift (`SIL -> SI5CO`) or blocks unauthorized tier symbols. |
| **Tier-3 Bespoke Mandate** | Admin/Advisor authors & signs `commodity_advisory_profiles`; records customer confirmation timestamp. | Verifies `customerConfirmed == true` and SHA-256 mandate checksum for any account `> 500M VND`. |
| **Margin, Session & `FND`** | Publishes versioned `commodity_contract_specs` (`120%` MXV margin, `mandatory_close_at` pre-`FND`) & `commodity_trading_sessions`. | Blocks orders when market session is closed, within `pre_fnd_cutoff_hours` of mandatory liquidation, or when `available_margin < required_margin`. |
| **Execution Safety** | Enforces 11-state CAS job claim fence (`/jobs/:id/start`) and platform/account Kill-Switch. | Enforces stale-quote rejection, fat-finger price bands, integer lot caps, daily/max DD circuit breakers, SQLite WAL pre-send journaling, and `UNKNOWN` timeout lock. |
