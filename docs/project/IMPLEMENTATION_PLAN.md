# Production SaaS Implementation Plan (`IMPLEMENTATION_PLAN.md`)

## 1. Strategic Transformation Mandate

Transform the existing Python MetaTrader 5 Automated Trading Desktop Tool (`d:\MT5_Auto_Trader`) and React 19 Web Application (`fx-bot-web`) into a commercial multi-tenant SaaS platform following the **14-Task Incremental Workflow** (`MASTER PROJECT RULE` Section 15), while preserving **100% of existing trading strategy and 18D AI code untouched** (`mt5_engine.py`, `indicators.py`, `ai_learner.py`, `backtest_engine.py`, `news_filter.py`, `config.py`).

---

## 2. Non-Negotiable Architectural & Security Pillars

1. **Modular Monolith Cloud Control Plane + Customer-Side MT5 Execution (`ADR-001`, `ADR-002`)**:
   - Customers run their own official MetaTrader 5 terminal + Python 18D AI Strategy Engine + `agent/` Safety & Lease Wrapper on their Windows PC or Windows VPS using outbound HTTPS (`443`) only.
2. **Zero Cloud Custody of MT5 Trading Passwords (`ADR-004`)**:
   - `mt5_accounts` has zero password columns; every API endpoint enforces `assertZeroCredentialFields()` (`400 MT5_PASSWORD_UPLOAD_FORBIDDEN`); PostgreSQL PL/pgSQL triggers scrub sensitive JSONB keys (`[REDACTED_BY_DB_GUARD]`).
3. **5-Role PostgreSQL 16 `FORCE ROW LEVEL SECURITY` (`ADR-007`)**:
   - Runtime API connects strictly as `app_login` (`NOSUPERUSER`, `NOBYPASSRLS`) -> `SET LOCAL ROLE app_rw` with `SET LOCAL app.current_user_id`. All `41` canonical tables enforce `ENABLE + FORCE ROW LEVEL SECURITY`.
4. **Dual-Currency (`VND` & `USD`) & Dual-Billing (`FIXED_DURATION` & `RECURRING`) (`ADR-005`, `ADR-006`)**:
   - Exact `BIGINT` minor units (`VND` đồng / `USD` cents), provider-neutral `PaymentProviderAdapter` (`STRIPE`, `PAYPAL`, `MOMO`, `VNPAY`, `SEPAY_VIETQR`), fail-closed raw-body webhook verification, and non-withdrawable **15% Affiliate Software Time-Extension Ledger** (`plans.tier_value_weight` normalized, two-stage refund clawback).
5. **Independent Principal Security Review Gates**:
   - Every milestone (`TASK 01` -> `TASK 14`) is gated by the independent `principal-reviewer` audit requiring `VERDICT: APPROVED` (`0 CRITICAL`, `0 HIGH`).

---

## 3. 14-Task Execution Matrix

| Task | Phase | Title | Status | Verification Gate |
|---|---|---|---|---|
| `TASK 01` | Phase 0 | Existing Project Audit (`docs/audit/*`) | Completed | `APPROVED` |
| `TASK 02` | Phase 1 | Target SaaS Architecture, ADRs & STRIDE Threat Model (`36` docs) | Completed | `APPROVED` |
| `TASK 03` | Phase 2 | PostgreSQL 16 Schema (`41` tables), Migrations, 5-Role `FORCE RLS` & Seed | Completed (`17/17` tests) | `APPROVED` |
| `TASK 04` | Phase 3 | Authentication, Argon2id, Ed25519 JWTs, AES-256-GCM TOTP 2FA, Google PKCE | Completed (`11/11` tests w/ T05) | `APPROVED` |
| `TASK 05` | Phase 3 | 3-Tier RBAC (`USER`, `ADMIN`, `SUPER_ADMIN`), Mandatory Admin MFA & RLS | Completed (`11/11` tests) | `APPROVED` |
| `TASK 06` | Phase 4 | Subscription State Machine, 17-Feature Entitlements & 15% Affiliate Time Ledger | Completed (`14/14` tests w/ T07) | `APPROVED` |
| `TASK 07` | Phase 4 | Payment Provider Adapters (`VND`/`USD`), Signed Webhooks, Invoices & Refunds | Completed (`14/14` tests) | `APPROVED` |
| `TASK 08` | Phase 5 | License Management, Cryptographic Device PoP & Ed25519 Entitlement Leases | Completed (`9/9` tests w/ T09) | `APPROVED` |
| `TASK 09` | Phase 6–7 | Zero-Password MT5 Registry, 3-Layer Signed Agent Gateway & 11-State Jobs | Completed (`9/9` tests) | `APPROVED` |
| `TASK 10` | Phase 6 | Python Customer-Side Agent Safety Wrapper (`agent/`, DPAPI, SQLite WAL, `RiskGuard`) | Completed (`8/8` mocked-MT5 tests) | `APPROVED` |
| `TASK 11` | Phase 8 | Audited Admin Control Plane, Global Safety Policy & React 19 `fx-bot-web` SPA | Completed (`6/6` backend + Vite build) | `APPROVED` |
| `TASK 12` | Phase 9 | Docker, Private Network Compose, OpenAPI 3.1, CI/CD & Live `pg_dump`/`pg_restore` Drill | Completed (`db:backup-drill` verified) | Final Gate (`T12–T14`) |
| `TASK 13` | Phase 10 | Comprehensive Automated Security & Reliability Validation Suites | Completed (`13/13` tests) | Final Gate (`T12–T14`) |
| `TASK 14` | Phase 11 | End-to-End Staging Validation, Documentation Audit & Production Launch Readiness | Completed (`70/70` backend + `8/8` Python + Vite build) | Final Gate (`T12–T14`) |
