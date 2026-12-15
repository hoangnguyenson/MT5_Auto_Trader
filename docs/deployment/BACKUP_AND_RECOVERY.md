# Database Backup and Recovery Runbook — AURA FX / APEX SNIPER SaaS

## 1. Backup Policy & RPO / RTO Targets

- **Primary Database**: PostgreSQL 16.6 (`41` canonical tables + `schema_migrations`, 5-role `FORCE ROW LEVEL SECURITY` across `app_migrator`, `app_rw`, `app_login`, `app_audit_definer`, `app_lookup_definer`, and SHA-256 hash-chained `audit_logs`).
- **Recovery Point Objective (RPO)**:
  - **Managed Cloud PostgreSQL (Recommended)**: Continuous WAL archiving (Point-in-Time Recovery, RPO `< 5 minutes`) + daily automated snapshots retained for 35 days.
  - **Self-Hosted Docker / VPS Supplement**: Automated every-6-hour `pg_dump -Fc` custom-format logical backups encrypted with AES-256 (`age` / `gpg` / KMS) and uploaded to off-site S3/R2 object storage with Object Lock (immutability against ransomware).
- **Recovery Time Objective (RTO)**: `< 30 minutes` using the verified `pg_restore` procedure below.

---

## 2. Creating an On-Demand Encrypted Logical Backup

Always run `pg_dump` with `-Fc` (compressed custom archive format with internal checksums):
```bash
TIMESTAMP=$(date -u +"%Y%m%dT%H%M%SZ")
pg_dump \
  -h 127.0.0.1 -p 5432 \
  -U postgres \
  -Fc --no-acl \
  -f "/backups/apex_sniper_saas_${TIMESTAMP}.dump" \
  apex_sniper_saas

sha256sum "/backups/apex_sniper_saas_${TIMESTAMP}.dump" > "/backups/apex_sniper_saas_${TIMESTAMP}.dump.sha256"
```
*(When restoring onto an identical pre-bootstrapped 5-role cluster, `--no-acl` may also be omitted; either way, always execute the canonical 5-role ACL verification/re-application block in Step 4 below.)*

---

## 3. Verified Restoration Procedure

1. **Halt API Writes / Enable Maintenance Window**:
   - Stop the `api` container (`docker compose stop api`) so no concurrent webhook or lease writes occur mid-cutover.
2. **Verify Backup Archive Checksum**:
   ```bash
   sha256sum -c "/backups/apex_sniper_saas_${TIMESTAMP}.dump.sha256"
   ```
3. **Restore into a Clean Target Database**:
   ```bash
   psql -h 127.0.0.1 -U postgres -c "CREATE DATABASE apex_sniper_saas_restored OWNER app_migrator ENCODING 'UTF8';"
   pg_restore \
     -h 127.0.0.1 -U postgres \
     -d apex_sniper_saas_restored \
     --exit-on-error \
     "/backups/apex_sniper_saas_${TIMESTAMP}.dump"
   ```
4. **Re-Apply Full 5-Role Least-Privilege ACL Contract & Smoke-Test Write + Lookup Paths**:
   Execute the exact 5-role ACL block (`POST_RESTORE_5_ROLE_ACL_SQL` from `backend/scripts/backup_restore_verify.ts`, mirroring `0002_triggers_roles_and_rls.sql`):
   ```sql
   REVOKE ALL ON SCHEMA public FROM PUBLIC;
   GRANT ALL ON SCHEMA public TO app_migrator;
   GRANT USAGE ON SCHEMA public TO app_rw, app_audit_definer, app_lookup_definer;
   REVOKE CREATE ON SCHEMA public FROM app_audit_definer, app_lookup_definer;

   REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, app_login;
   REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, app_login;
   REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC, app_login;

   ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC;
   ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC;
   ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC;

   GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw;
   REVOKE UPDATE, DELETE ON TABLE
     public.audit_logs,
     public.admin_actions,
     public.subscription_events,
     public.license_events,
     public.device_events,
     public.execution_job_events,
     public.affiliate_credit_events
   FROM app_rw;
   REVOKE DELETE ON TABLE public.payment_webhook_events FROM app_rw;
   REVOKE ALL ON TABLE public.schema_migrations FROM PUBLIC, app_login;
   REVOKE INSERT, UPDATE, DELETE ON TABLE public.schema_migrations FROM app_rw;
   GRANT SELECT ON TABLE public.schema_migrations TO app_rw;

   GRANT SELECT ON TABLE public.audit_logs TO app_audit_definer;
   GRANT SELECT ON TABLE
     public.users,
     public.user_profiles,
     public.auth_verification_tokens,
     public.user_sessions,
     public.device_sessions,
     public.orders,
     public.subscriptions,
     public.devices
   TO app_lookup_definer;
   GRANT SELECT, INSERT, UPDATE ON TABLE public.desktop_auth_handoffs TO app_lookup_definer;

   GRANT EXECUTE ON FUNCTION public.digest(bytea, text) TO app_rw, app_audit_definer;
   GRANT EXECUTE ON FUNCTION public.digest(text, text) TO app_rw, app_audit_definer;

   GRANT EXECUTE ON FUNCTION public.fn_redact_sensitive_jsonb(JSONB) TO app_rw, app_audit_definer;
   GRANT EXECUTE ON FUNCTION public.fn_touch_updated_at() TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_forbid_append_only_mutation() TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_redact_audit_logs_jsonb() TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_redact_webhook_jsonb() TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_redact_agent_event_jsonb() TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_enforce_license_max_devices() TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_enforce_execution_job_guards() TO app_rw;

   GRANT EXECUTE ON FUNCTION public.app_current_user_id() TO app_rw, app_lookup_definer;
   GRANT EXECUTE ON FUNCTION public.app_is_privileged_context() TO app_rw, app_lookup_definer;
   GRANT EXECUTE ON FUNCTION public.fn_compute_audit_entry_hash(
     BIGINT, UUID, UUID, VARCHAR, UUID, VARCHAR, VARCHAR, VARCHAR, TEXT, JSONB, JSONB, JSONB, VARCHAR, VARCHAR, VARCHAR, TIMESTAMPTZ, CHAR
   ) TO app_rw, app_audit_definer;

   GRANT EXECUTE ON FUNCTION public.fn_resolve_user_for_login(TEXT) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_user_by_verification_token(VARCHAR, CHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_user_by_session_refresh_hash(CHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_device_session_by_refresh_hash(CHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_referrer_by_code(VARCHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_order_tenant(UUID, VARCHAR, VARCHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_subscription_tenant_by_provider_ref(UUID, VARCHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_resolve_device_tenant(UUID, CHAR) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_create_desktop_handoff(UUID, CHAR, CHAR, VARCHAR, BOOLEAN, TIMESTAMPTZ) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_complete_desktop_handoff(CHAR, UUID) TO app_rw;
   GRANT EXECUTE ON FUNCTION public.fn_consume_desktop_handoff(CHAR, CHAR) TO app_rw;
   ```
   Then verify:
   1. Direct `app_login` queries without `SET LOCAL ROLE app_rw` fail with SQLSTATE `42501`.
   2. `fn_resolve_user_for_login(...)` (`app_lookup_definer`) succeeds under `SET LOCAL ROLE app_rw`.
   3. All `41` canonical tables have `relrowsecurity = TRUE` and `relforcerowsecurity = TRUE`.
   4. A live `appendAuditLog()` write (`app_audit_definer` trigger) succeeds and `verifyAuditHashChain()` returns `{ valid: true }` across the entire restored + extended `audit_logs` chain.
5. **Cut Over & Resume API**:
   - Swap database names (`ALTER DATABASE ... RENAME TO ...`) or point `DATABASE_URL` / `MIGRATION_DATABASE_URL` to the verified restored database, then start `api` (`docker compose start api`) and confirm `/health/ready` returns `200 OK`.

---

## 4. Automated Backup & Restore Verification Drill

This repository includes an automated, executable end-to-end backup & restoration verification script (`backend/scripts/backup_restore_verify.ts`) invoked via:
```bash
cd backend
npm run db:backup-drill
```
The drill performs:
1. Live `pg_dump -Fc` against the running PostgreSQL 16.6 database and computes the archive SHA-256 digest.
2. Clean `CREATE DATABASE mt5_saas_restore_drill_test` and `pg_restore --exit-on-error`.
3. Re-application of the full 5-role least-privilege ACL contract (`POST_RESTORE_5_ROLE_ACL_SQL`), asserting raw `app_login` denial (`42501`) and `payment_webhook_events` `DELETE` denial (`42501`).
4. Post-restore functional verification of `fn_resolve_user_for_login` (`app_lookup_definer`), `41`-table `ENABLE + FORCE ROW LEVEL SECURITY`, 100% row-count parity, a live post-restore `appendAuditLog()` write (`app_audit_definer` hash-chain trigger), and full SHA-256 `verifyAuditHashChain()` validation.
5. Automatic teardown of the temporary drill database and dump artifact.
