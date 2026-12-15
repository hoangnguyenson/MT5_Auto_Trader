# Changelog (`CHANGELOG.md`)

All notable architectural, security, database, backend, agent, and web frontend milestones for the **AURA FX / APEX SNIPER MT5 Automated Trading SaaS Platform**.

## [1.0.0-rc1] — 2026-12-15 (Production Readiness Candidate — Tasks 01–14)

### Added
- **Phase 0 & Phase 1 Audit & Architecture (`TASKS 01–02`)**:
  - Complete audit of Python MT5 trading desktop suite & React 19 web frontend (`docs/audit/*`).
  - 36 production architecture documents, 10 ADRs (`ADR-001` through `ADR-010`), 41-table relational specification, and STRIDE threat model (`docs/architecture/*`, `docs/database/*`, `docs/security/*`).
- **Phase 2 Database Foundation (`TASK 03`)**:
  - 41 Drizzle ORM PostgreSQL 16 schema tables, reproducible migrations (`0001_initial_foundation.sql`, `0002_triggers_roles_and_rls.sql`), 5-role least-privilege model (`app_login -> app_rw` with `FORCE ROW LEVEL SECURITY`), JSONB credential redaction trigger, SHA-256 hash-chained `audit_logs`, and idempotent VND/USD catalog seed.
- **Phase 3 Authentication & RBAC (`TASKS 04–05`)**:
  - Argon2id (`64 MiB/t=3`) password hashing, separated Ed25519 asymmetric keypairs (`web-api` vs `mt5-agent` JWTs and offline Entitlement Leases), AES-256-GCM encrypted RFC 6238 TOTP 2FA, Google OAuth 2.0 PKCE `S256` with 2-step MFA challenge, `HttpOnly` refresh token family rotation with reuse revocation trap, double-submit CSRF + `Origin` protection, and 3-tier RBAC (`USER`, `ADMIN`, `SUPER_ADMIN`).
- **Phase 4 Billing, Payment Adapters & 15% Affiliate Time Ledger (`TASKS 06–07`)**:
  - Dual-currency (`VND`, `USD` `BIGINT` minor units) & dual-billing (`FIXED_DURATION`, `RECURRING` across `1, 3, 6, 12` months) subscription engine, 17-feature entitlement snapshot compiler, 6 payment adapters (`Stripe`, `PayPal`, `MoMo`, `VNPay`, `SePay VietQR`, non-prod `SANDBOX_SIM`), idempotent signed webhook processor with mismatch quarantine, and non-withdrawable **15% Affiliate Software Time-Extension Ledger** with two-stage refund clawback.
- **Phase 5 & 6 Licensing, Zero-Password MT5 & Customer-Side Agent Safety (`TASKS 08–10`)**:
  - Ed25519 device Proof-of-Possession enrollment, clone/token-reuse trap, signed offline-verifiable Entitlement Leases, zero-password MT5 account registry, 3-layer signed Agent Gateway (`/api/v1/agent/*`), 11-state execution jobs with synchronous Cloud CAS `/start` fence and `EXECUTING -> UNKNOWN` uncertain-order reconciliation.
  - Non-invasive Python `agent/` Safety Wrapper (`dpapi_store.py`, `local_state.py`, `lease_verifier.py`, `risk_guard.py`, `cloud_client.py`, `engine_adapter.py`) preserving 100% of existing trading strategy and 18D AI modules untouched.
- **Phase 8 Audited Admin Control Plane & React 19 Web SPA (`TASK 11`)**:
  - Phase 8 Admin REST API (`/api/v1/admin/*`), serialized `GlobalTradingSafetyPolicy` (`pg_advisory_xact_lock`), signed Windows installer release endpoints (`/api/v1/releases/*`), and full React 19 `fx-bot-web` integration (`AdminConsolePanel.tsx`, in-memory JWT + CSRF `AuthContext.tsx`, 2-step Google TOTP `GoogleAuthFlowPage.tsx`, live `DashboardPage.tsx` & `LandingPage.tsx`).
- **Phase 9, 10 & 11 Infrastructure, Security Validation & Launch Readiness (`TASKS 12–14`)**:
  - Multi-stage non-root `backend/Dockerfile`, private-network `docker-compose.yml`, `GET /api/v1/openapi.json` (OpenAPI 3.1), GitHub Actions CI (`.github/workflows/ci.yml`), verified live PostgreSQL 16.6 `pg_dump`/`pg_restore` drill (`backend/scripts/backup_restore_verify.ts`), comprehensive `security_suite.test.ts` & `reliability_suite.test.ts` (`70/70` cumulative backend tests + `8/8` Python mocked-MT5 tests), and complete Phase 11 Deployment, Operations, Security, and Project documentation.
