# DATABASE MIGRATION & INITIALIZATION GUIDE (`MIGRATION_GUIDE.md`)

- **Document ID**: `DB-IMPL-03`
- **Task**: `TASK 03 — Database Schema & Migrations`
- **Date**: `2026-12-11`

---

## 1. Architecture of the Migration System

Migrations live in `backend/src/db/migrations/` and run over native PostgreSQL 16 TCP using `MIGRATION_DATABASE_URL` (`app_migrator`, non-superuser schema owner):

1. `0001_initial_foundation.sql` — Enables `pgcrypto` and creates all **41 canonical tables**, composite tenant foreign keys, PostgreSQL 16 column-targeted `ON DELETE SET NULL (<col>)` constraints, `CHECK` constraints, B-tree indexes, and partial unique indexes.
2. `0002_triggers_roles_and_rls.sql` — Enforces least-privilege role grants (`app_login -> app_rw`), creates `app_audit_definer` (`fn_enforce_audit_log_hash_chain()`) and `app_lookup_definer` (11 narrow pre-tenant UUID resolvers), attaches JSONB secret-redaction triggers, `FOR UPDATE` device quota trigger, 11-state execution job FSM trigger, append-only immutability triggers, and `ENABLE` + `FORCE ROW LEVEL SECURITY` across all 41 tables.

Every applied migration is recorded in `public.schema_migrations` with its SHA-256 checksum under advisory lock `pg_advisory_xact_lock(2026121199)`:
- Re-running `npm run db:migrate` is 100% idempotent.
- Modifying an already-applied `.sql` file fails closed with a checksum drift error.

---

## 2. Local Development Commands

Run from `d:\MT5_Auto_Trader\backend`:

```powershell
# 1. Ensure local PostgreSQL 16.6 is running on 127.0.0.1:55432, bootstrap roles & databases
npm run db:pg:ensure

# 2. Run pending SQL migrations as app_migrator
npm run db:migrate

# 3. Seed idempotent roles, permissions, payment providers, VND/USD plans & entitlements
npm run db:seed

# 4. Full one-command initialization + RLS & hash-chain posture verification
npm run db:init

# 5. Verify 41 tables, FORCE RLS posture, NOBYPASSRLS runtime role, and audit hash chain
npm run db:verify

# 6. Run automated PostgreSQL 16 test suite against isolated mt5_saas_test database
npm run test:db
```

---

## 3. Production & Staging Migration Procedure

1. **Cluster Role Bootstrap (One-Time DBA Step)**:
   - Provision non-superuser roles `app_migrator`, `app_login` (`NOINHERIT NOBYPASSRLS`), `app_rw` (`NOLOGIN NOBYPASSRLS`), `app_audit_definer` (`NOLOGIN BYPASSRLS`), and `app_lookup_definer` (`NOLOGIN BYPASSRLS`).
   - Grant `app_rw` to `app_login`, grant `app_audit_definer` and `app_lookup_definer` to `app_migrator`, and install `CREATE EXTENSION IF NOT EXISTS pgcrypto;`.
2. **Pre-Migration Backup**:
   - Trigger an automated PostgreSQL snapshot / logical backup before running new migrations in staging or production.
3. **Execute Forward-Only Migration**:
   - Run `MIGRATION_DATABASE_URL=... npm run db:migrate` followed by `DATABASE_URL=... npm run db:verify`.
4. **Rollback Policy**:
   - Down-migration scripts (`backend/src/db/migrations/down/*.down.sql`) are strictly guarded in code (`rollbackAllMigrationsForTest`) to execute **only** on databases ending in `_test`.
   - In production, never drop financial, license, or audit tables; roll back additive changes via a new forward compensating migration or point-in-time recovery (PITR) from a verified backup.

---

## 4. Legacy `db.json` Handling

- The legacy prototype web file `fx-bot-web/server/data/db.json` (which stored demo/test accounts with static-salted SHA-256 hashes) is left untouched on disk so zero legacy files are destroyed, and is **retired** in favor of clean 100% native **Argon2id** accounts in PostgreSQL 16 (`ADR-007` & confirmed user decision `A3`).
