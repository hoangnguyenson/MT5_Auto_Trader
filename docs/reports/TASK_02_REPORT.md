# TASK 02 REPORT — PRODUCTION SAAS ARCHITECTURE DESIGN (`TASK_02_REPORT.md`)

- **Task**: `TASK 02 — Production SaaS Architecture Design` (Phase 1 — Architecture Design Only)
- **Date**: `2026-12-11`
- **Status**: `COMPLETED — SUBMITTED TO INDEPENDENT SECURITY & ARCHITECTURE REVIEW GATE`

---

## 1. Objective

Analyze the verified Phase 0 audit outputs (`TASK 01`) and actual source code across `d:\MT5_Auto_Trader` and `fx-bot-web`, then produce a complete, security-hardened, multi-tenant commercial SaaS architecture, 40-table PostgreSQL 16 database design, STRIDE threat model, 10 ADRs, and dependency-aware implementation roadmap (`TASK 03` -> `TASK 14`) **without modifying any existing production source code**.

---

## 2. Files Inspected

- Phase 0 Audit Deliverables:
  - `docs/audit/PROJECT_AUDIT.md`
  - `docs/audit/EXISTING_ARCHITECTURE.md`
  - `docs/audit/SECURITY_GAP_ANALYSIS.md`
  - `docs/audit/TECHNICAL_DEBT.md`
- Verified against actual codebase references in `d:\MT5_Auto_Trader\{main.py,config.py,mt5_engine.py,auth_license.py,gui_app.py,installer_builder/*}` and `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web\{package.json,server/app.ts,server/db.ts,server/mail_oauth.ts,src/*}`.

---

## 3. Files Created (`26` Architecture, ADR, Database, Security, Deployment & Project Documents)

- **Core System, Agent & Billing Architecture (`docs/architecture/`)**:
  1. `docs/architecture/SYSTEM_ARCHITECTURE.md`
  2. `docs/architecture/TECHNOLOGY_DECISIONS.md`
  3. `docs/architecture/MT5_EXECUTION_ARCHITECTURE.md`
  4. `docs/architecture/MT5_AGENT_ARCHITECTURE.md`
  5. `docs/architecture/AGENT_COMMUNICATION_PROTOCOL.md`
  6. `docs/architecture/TRADING_JOB_STATE_MACHINE.md`
  7. `docs/architecture/AGENT_DEPLOYMENT.md`
  8. `docs/architecture/BILLING_ARCHITECTURE.md`
  9. `docs/architecture/PAYMENT_PROVIDER_ADAPTER.md`
  10. `docs/architecture/SUBSCRIPTION_STATE_MACHINE.md`
  11. `docs/architecture/ENTITLEMENT_ARCHITECTURE.md`
  12. `docs/architecture/LICENSE_DEVICE_MANAGEMENT.md`
  13. `docs/architecture/SCALABILITY_AND_COST.md`
  14. `docs/architecture/CLOUD_INFRASTRUCTURE.md`
  15. `docs/architecture/DEPLOYMENT_TOPOLOGY.md`
- **Architecture Decision Records (`docs/architecture/adr/`)**:
  16–25. `ADR-001.md` through `ADR-010.md`
- **Database Architecture (`docs/database/`)**:
  26. `docs/database/PRODUCTION_DATABASE_DESIGN.md`
  27. `docs/database/ENTITY_RELATIONSHIP.md`
  28. `docs/database/DATA_RETENTION_POLICY.md`
- **Security & Threat Model (`docs/security/`)**:
  29. `docs/security/MT5_SECURITY_MODEL.md`
  30. `docs/security/THREAT_MODEL.md`
  31. `docs/security/SECURITY_ARCHITECTURE.md`
- **Deployment & Roadmap (`docs/deployment/`, `docs/project/`, `docs/reports/`)**:
  32. `docs/deployment/CLOUD_INFRASTRUCTURE.md`
  33. `docs/deployment/DEPLOYMENT_TOPOLOGY.md`
  34. `docs/deployment/ENVIRONMENT_STRATEGY.md`
  35. `docs/project/IMPLEMENTATION_ROADMAP.md`
  36. `docs/reports/TASK_02_REPORT.md`

---

## 4. Files Modified

- `docs/project/PROGRESS.md` (updated task tracker).
- **Zero (`0`) existing production Python or Web source files modified.**

---

## 5. Summary of Major Architecture & Security-Critical Decisions

1. **Modular Monolith Backend at `d:\MT5_Auto_Trader\backend\` (`ADR-001`)**: Node.js 22+ TypeScript (`Express` + `Zod` + `Drizzle ORM` + raw versioned PL/pgSQL migrations) deployed as `saas-api` + `saas-worker` sharing PostgreSQL 16 and Redis 7, connecting cleanly to `fx-bot-web` while keeping Python trading code untouched.
2. **Customer-Side MT5 Execution (`ADR-002`, `ADR-004`)**: Agent runs in the customer's interactive Windows User Session alongside `terminal64.exe` (`asInvoker`, no Session-0 service incompatibility), connects outbound-only over HTTPS TLS 1.3 (`ADR-003`), and **never uploads MT5 trading passwords to the cloud**.
3. **11-State Trading Job FSM & Broker Reconciliation (`ARCH-05`)**: Timed-out or ambiguous `order_send` calls (`None` / `10012` / `10031`) transition to `UNKNOWN` (`reconciliation_required = true`) and reconcile against `mt5.positions_get()` + `mt5.history_deals_get()` via local SQLite `order_intents` (`client_order_id`) before any retry; emergency close scopes strictly to `pos.magic == config.magic_number` by default.
4. **Provider-Neutral Dual-Market Billing (`ADR-005`, `ADR-006`)**: `BIGINT` minor units (`VND` dong, `USD` cents), explicit per-currency `plan_prices`, database-enforced `FIXED_DURATION` non-auto-renewal, capability-checked `RECURRING` billing, raw-body signature-verified idempotent webhooks, and 15% non-withdrawable affiliate time-extension seconds with refund clawback.
5. **Persistent Tenant License Across Renewals & Upgrades (`ARCH-11`)**: `licenses` links via updatable `current_subscription_id` + append-only `license_events` (eliminating rigid `1:1` subscription-to-license breakage on renewals or `Fixed -> Recurring` switches).
6. **Cryptographic Device Identity (`ADR-008`)**: Per-device DPAPI-protected Ed25519 keypair + single-use rotating `device_sessions` refresh families + secondary HWID clone-detection signal.
7. **4-Layer Multi-Tenant PostgreSQL 16 Security & Monotonic Audit Chain (`ADR-007`, `SEC-ARCH-03`)**: Application filters + Composite Same-Tenant FKs + Non-superuser `app_login -> app_rw` (`NOBYPASSRLS`) + `FORCE ROW LEVEL SECURITY` on all tenant & system/admin tables + PostgreSQL `seq_no IDENTITY` PL/pgSQL `BEFORE INSERT` SHA-256 hash-chain trigger.

---

## 6. Database Changes

- Designed only (`41` normalized entities including `affiliate_credit_events` with full column-level canonical specifications documented in `docs/database/PRODUCTION_DATABASE_DESIGN.md` Rev 2, incorporating `app_audit_definer` lock-ordered `seq_no` hash chaining, `app_lookup_definer` scoped pre-tenant bootstrap resolvers, PostgreSQL 16 column-targeted `ON DELETE SET NULL (<col>)` composite FKs, `SUPERSEDED` subscription carry-over continuity, and `PENDING_AGENT_PROOF` anti-squatting ownership proof); zero migrations executed during `TASK 02` per specification.

---

## 7. Tests & Verifications Executed

- Verified `git status --short` confirms **zero** existing tracked files in `d:\MT5_Auto_Trader` were modified (`?? docs/` only).
- Submitted all `TASK 02` architecture deliverables to the **Independent Principal Security & Architecture Reviewer (`principal-reviewer`)** gate prior to starting `TASK 03`.

---

## 8. Known Issues, Unresolved External Questions & Remaining Risks

- **External Legal/Merchant Verification Items (Cannot be verified from source code — flagged for Business Owner before Live Launch)**:
  1. Merchant entity jurisdiction for **Stripe USD** (foreign LLC / Singapore entity vs. PayPal / Merchant-of-Record alternative if operating solely under a Vietnamese domestic entity).
  2. Registered Vietnamese business tax code (`MST`) eligibility for **MoMo Recurring Tokenization API** (until enabled by MoMo, Vietnam checkout safely exposes `FIXED_DURATION` via MoMo/VNPay/SePay).
  3. Acquisition of an **OV/EV Windows Authenticode Code-Signing Certificate** for `Setup_Apex_Sniper_VIP.exe` to eliminate Windows SmartScreen warnings for new customers.

---

## 9. Recommended Next Task (`TASK 03` Specification)

- **`TASK 03 — Database Schema & Migrations (Verified on Real PostgreSQL 16 TCP)`**:
  1. Provision a real local **PostgreSQL 16 x64 TCP Server** (`initdb` + `pg_ctl` on `127.0.0.1:55432`) so `pg.Pool` (`node-postgres`) runs against real PostgreSQL 16 (not WASM emulation).
  2. Implement `d:\MT5_Auto_Trader\backend\` TypeScript foundation, Drizzle ORM models for all `40` tables, versioned SQL migrations (`0001_initial_foundation.sql`, `0002_triggers_roles_and_rls.sql`), non-superuser `app_login -> app_rw` connection wrapper, idempotent seed data, and `>= 15` automated Vitest tests (including concurrent `Promise.all` hash-chain, concurrent device activation quota lock, and cross-tenant RLS denial).
