# TASK 02 — FINAL REPORT (`Database Design & Additive PostgreSQL 16 Migrations`)

- **Date**: `2026-12-23`
- **Status**: `COMPLETED`
- **Prerequisite Reviewed**: `docs/COMMODITY/TASK00_DATABASE_ASSESSMENT.md` & `docs/COMMODITY/TASK01_FINAL_REPORT.md`.

## 1. Files Created
- `backend/src/db/schema/commodity.ts` — Drizzle ORM definitions & `CANONICAL_30_COMMODITY_TABLES` covering all 30 Commodity & Silver Capital-Tier tables (`NUMERIC` financial precision, `TIMESTAMPTZ` UTC timestamps, composite tenant foreign keys).
- `backend/src/db/migrations/commodity/0003_commodity_domain_additive.sql` — Additive PostgreSQL 16 DDL for all 30 `commodity_*` tables (zero modifications to existing 41 FX/SaaS tables).
- `backend/src/db/migrations/commodity/0004_commodity_rls_and_triggers.sql` — 5-role ACL grants (`app_rw`), `REVOKE UPDATE, DELETE` on append-only Commodity ledgers (`commodity_fills`, `commodity_execution_events`, `commodity_execution_job_events`), `ENABLE + FORCE ROW LEVEL SECURITY` on all 30 tables, `TENANT_PRIVATE` market-data redistribution guard, `fn_redact_commodity_jsonb()`, and `UNKNOWN` timeout `reconciliation_required` guard trigger.
- `backend/src/db/migrations/commodity/down/0004_commodity_rls_and_triggers.down.sql` & `0003_commodity_domain_additive.down.sql` — Verified non-destructive rollback scripts restoring the exact 41-table FX state.
- `backend/src/db/commodity_seed.ts` — Idempotent seed for Commodity RBAC permissions, Commodity plan entitlements, `PAPER_SIM` / `CQG_WEBAPI [GATED]` / `MXV_MEMBER_GW [GATED]` brokers, versioned MXV Silver & Mini Agri contracts (`SI5CO`, `SIL`, `XC`, `XB`, `SIE`), 3-Tier Capital Routing policies (`<200M` / `200-500M` / `>500M`), baseline Silver strategy, and governed read-only AI regime model.

## 2. Files Modified
- `backend/src/db/schema/index.ts` — Exported `commodity.ts` alongside preserved `CANONICAL_41_TABLES`.
- `backend/src/db/migrate.ts` — Added feature-flagged `includeCommodity` support, `runCommodityMigrations()`, and `rollbackCommodityMigrationsForTest()`.
- `backend/src/db/cli.ts` & `backend/package.json` — Added `db:migrate:commodity` and `db:seed:commodity` scripts.
- `backend/scripts/backup_restore_verify.ts` — Extended `POST_RESTORE_5_ROLE_ACL_SQL` dynamically to enforce append-only revokes and function grants when Commodity tables are present.

## 3. Verification Commands & Results
- `cd backend && npm run typecheck`: **`0` errors**.
- `npx vitest run tests/commodity_domain_e2e.test.ts`: Verified all `41 + 30 = 71` tables enforce `ENABLE + FORCE ROW LEVEL SECURITY`, `app_login` direct queries fail with `42501`, append-only ledgers reject `DELETE`/`UPDATE`, `fn_redact_commodity_jsonb` scrubs secret keys, and `rollbackCommodityMigrationsForTest` cleanly restores the exact 41-table FX state with valid SHA-256 `audit_logs`.
