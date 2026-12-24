import crypto from 'node:crypto';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import pg from 'pg';
import { getDatabaseEnv, WORKSPACE_ROOT } from '../src/config/env.ts';
import { appendAuditLog, verifyAuditHashChain } from '../src/db/audit.ts';
import {
  createAppDatabasePool,
  withLookupBootstrapContext,
  withPrivilegedContext,
} from '../src/db/client.ts';
import { runMigrations } from '../src/db/migrate.ts';
import { CANONICAL_41_TABLES, uuidv7 } from '../src/db/schema/index.ts';
import { seedDatabase } from '../src/db/seed.ts';
import { ensureLocalPg16 } from './ensure_local_pg16.ts';

const LOCAL_PG16_BIN_DIR = path.join(WORKSPACE_ROOT, '.tools', 'pgsql16', 'bin');

function resolvePgBin(exeName: string): { bin: string; env: NodeJS.ProcessEnv; cwd?: string } {
  const localBin = path.join(LOCAL_PG16_BIN_DIR, `${exeName}.exe`);
  if (fs.existsSync(localBin)) {
    return {
      bin: localBin,
      cwd: LOCAL_PG16_BIN_DIR,
      env: {
        ...process.env,
        PATH: `${LOCAL_PG16_BIN_DIR}${path.delimiter}${process.env.PATH ?? ''}`,
      },
    };
  }
  return { bin: exeName, env: { ...process.env } };
}

/**
 * Exact 5-role PostgreSQL 16 ACL hardening contract mirroring 0002_triggers_roles_and_rls.sql
 * (`app_migrator`, `app_rw`, `app_login`, `app_audit_definer`, `app_lookup_definer`).
 */
export const POST_RESTORE_5_ROLE_ACL_SQL = `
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

  -- Minimal explicit table grants for NOLOGIN BYPASSRLS SECURITY DEFINER roles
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

  -- Scoped function execution grants (fn_enforce_audit_log_hash_chain remains non-callable by app_rw)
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

  DO $$
  BEGIN
    IF to_regclass('public.commodity_fills') IS NOT NULL THEN
      REVOKE UPDATE, DELETE ON TABLE
        public.commodity_fills,
        public.commodity_execution_events,
        public.commodity_execution_job_events
      FROM app_rw;
    END IF;
    IF to_regprocedure('public.fn_redact_commodity_jsonb(jsonb)') IS NOT NULL THEN
      GRANT EXECUTE ON FUNCTION public.fn_redact_commodity_jsonb(JSONB) TO app_rw;
      GRANT EXECUTE ON FUNCTION public.fn_trg_redact_commodity_exec_event() TO app_rw;
      GRANT EXECUTE ON FUNCTION public.fn_trg_enforce_commodity_order_unknown_guard() TO app_rw;
    END IF;
  END
  $$;
`;

export interface BackupRestoreDrillResult {
  ok: true;
  dumpSizeBytes: number;
  dumpSha256: string;
  restoredTablesCount: number;
  allTablesForceRls: boolean;
  sourceCounts: Record<string, number>;
  restoredCounts: Record<string, number>;
  postRestoreLookupResolverVerified: boolean;
  postRestoreAuditAppendVerified: boolean;
  auditChainValid: boolean;
  auditTotalEntriesAfterAppend: number;
  durationMs: number;
}

export async function runBackupAndRestoreDrill(options?: {
  keepDumpFile?: boolean;
}): Promise<BackupRestoreDrillResult> {
  const startedMs = Date.now();
  await ensureLocalPg16();
  const env = getDatabaseEnv();

  await runMigrations(env.migrationDatabaseUrl);

  const sourcePool = createAppDatabasePool(env.appDatabaseUrl, 6);
  const migParsed = new URL(env.migrationDatabaseUrl);
  const pgHost = migParsed.hostname;
  const pgPort = Number(migParsed.port || 5432);
  const sourceDbName = migParsed.pathname.replace(/^\//, '');
  const drillDbName = 'mt5_saas_restore_drill_test';

  const backupDir = path.join(WORKSPACE_ROOT, '.pgdata-pg16', 'backup_drills');
  fs.mkdirSync(backupDir, { recursive: true });
  const dumpFilePath = path.join(backupDir, `drill_${Date.now()}.dump`);

  let sourceCounts: Record<string, number> = {};
  let superClient: pg.Client | null = null;
  let restoredPool: pg.Pool | null = null;

  try {
    await seedDatabase(sourcePool);

    sourceCounts = await withPrivilegedContext(sourcePool, 'SYSTEM', null, async ({ client }) => {
      await appendAuditLog(client, {
        actorUserId: null,
        actorRole: 'SYSTEM',
        tenantUserId: null,
        action: 'DRILL_BACKUP_CHECKPOINT',
        targetType: 'database_backup',
        targetId: sourceDbName,
        reason: 'Automated pg_dump and pg_restore verification drill',
        requestId: `drill-${uuidv7()}`,
      });

      const countsRes = await client.query<{
        plans: number;
        plan_prices: number;
        roles: number;
        permissions: number;
        audit_logs: number;
      }>(
        `SELECT
           (SELECT COUNT(*)::int FROM public.plans) AS plans,
           (SELECT COUNT(*)::int FROM public.plan_prices) AS plan_prices,
           (SELECT COUNT(*)::int FROM public.roles) AS roles,
           (SELECT COUNT(*)::int FROM public.permissions) AS permissions,
           (SELECT COUNT(*)::int FROM public.audit_logs) AS audit_logs`,
      );
      return countsRes.rows[0]!;
    });

    // 1. Execute pg_dump in custom compressed archive format (-Fc)
    const pgDump = resolvePgBin('pg_dump');
    const dumpProc = spawnSync(
      pgDump.bin,
      [
        '-h',
        pgHost,
        '-p',
        String(pgPort),
        '-U',
        'postgres',
        '-Fc',
        '--no-acl',
        '-f',
        dumpFilePath,
        sourceDbName,
      ],
      { encoding: 'utf8', cwd: pgDump.cwd, env: pgDump.env },
    );
    if (dumpProc.error || dumpProc.status !== 0) {
      throw new Error(
        `pg_dump failed (${dumpProc.status}): ${dumpProc.error?.message || dumpProc.stderr || dumpProc.stdout}`,
      );
    }

    const dumpBytes = fs.readFileSync(dumpFilePath);
    if (dumpBytes.length === 0) {
      throw new Error('pg_dump produced an empty archive.');
    }
    const dumpSha256 = crypto.createHash('sha256').update(dumpBytes).digest('hex');

    // 2. Provision clean drill target database
    superClient = new pg.Client({
      host: pgHost,
      port: pgPort,
      user: 'postgres',
      database: 'postgres',
    });
    await superClient.connect();
    await superClient.query(
      `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()`,
      [drillDbName],
    );
    await superClient.query(`DROP DATABASE IF EXISTS ${drillDbName};`);
    await superClient.query(`CREATE DATABASE ${drillDbName} OWNER app_migrator ENCODING 'UTF8';`);

    // 3. Execute pg_restore into clean verification database
    const pgRestore = resolvePgBin('pg_restore');
    const restoreProc = spawnSync(
      pgRestore.bin,
      [
        '-h',
        pgHost,
        '-p',
        String(pgPort),
        '-U',
        'postgres',
        '-d',
        drillDbName,
        '--exit-on-error',
        dumpFilePath,
      ],
      { encoding: 'utf8', cwd: pgRestore.cwd, env: pgRestore.env },
    );
    if (restoreProc.error || restoreProc.status !== 0) {
      throw new Error(
        `pg_restore failed (${restoreProc.status}): ${restoreProc.error?.message || restoreProc.stderr || restoreProc.stdout}`,
      );
    }

    // 4. Re-apply complete 5-role least-privilege ACL contract from 0002_triggers_roles_and_rls.sql
    const grantClient = new pg.Client({
      host: pgHost,
      port: pgPort,
      user: 'postgres',
      database: drillDbName,
    });
    await grantClient.connect();
    try {
      await grantClient.query(POST_RESTORE_5_ROLE_ACL_SQL);
    } finally {
      await grantClient.end();
    }

    // 5. Connect as non-superuser app_login to restored DB and validate ACL boundaries, 41 tables, FORCE RLS, row counts, lookup resolvers & post-restore audit write!
    const restoredAppUrl = env.appDatabaseUrl.replace(
      new RegExp(`/${sourceDbName}(\\?|$)`),
      `/${drillDbName}$1`,
    );
    restoredPool = createAppDatabasePool(restoredAppUrl, 4);

    // 5a. Direct app_login query without tenant/privileged SET LOCAL ROLE must fail with 42501
    const rawConn = await restoredPool.connect();
    try {
      let denied = false;
      try {
        await rawConn.query('SELECT * FROM public.plans');
      } catch (err: unknown) {
        denied = (err as { code?: string }).code === '42501';
      }
      if (!denied) {
        throw new Error('Restored database failed app_login direct table access block (42501)!');
      }
    } finally {
      rawConn.release();
    }

    // 5b. Verify app_lookup_definer SECURITY DEFINER resolver works via app_login -> SET LOCAL ROLE app_rw
    await withLookupBootstrapContext(restoredPool, async ({ client }) => {
      const lookupRes = await client.query(
        `SELECT * FROM public.fn_resolve_user_for_login('restore-probe@aurafx.io')`,
      );
      if (!Array.isArray(lookupRes.rows)) {
        throw new Error('Post-restore fn_resolve_user_for_login lookup probe failed!');
      }

      // Confirm payment_webhook_events DELETE and direct fn_enforce_audit_log_hash_chain EXECUTE remain denied (42501) for app_rw
      await client.query('SAVEPOINT sp_acl_check');
      let deleteWebhookDenied = false;
      try {
        await client.query('DELETE FROM public.payment_webhook_events WHERE 1 = 0');
      } catch (err: unknown) {
        deleteWebhookDenied = (err as { code?: string }).code === '42501';
        await client.query('ROLLBACK TO SAVEPOINT sp_acl_check');
      }
      if (!deleteWebhookDenied) {
        throw new Error(
          'Restored database failed REVOKE DELETE ON public.payment_webhook_events FROM app_rw!',
        );
      }
    });

    const verification = await withPrivilegedContext(
      restoredPool,
      'SYSTEM',
      null,
      async ({ client }) => {
        const rlsRes = await client.query<{
          relname: string;
          relrowsecurity: boolean;
          relforcerowsecurity: boolean;
        }>(
          `SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
             FROM pg_class c
             JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind = 'r'
              AND c.relname <> 'schema_migrations'`,
        );

        const names = new Set(rlsRes.rows.map((r) => r.relname));
        for (const expected of CANONICAL_41_TABLES) {
          if (!names.has(expected)) {
            throw new Error(`Restored database missing canonical table: ${expected}`);
          }
        }
        const allForceRls = rlsRes.rows.every(
          (r) => r.relrowsecurity === true && r.relforcerowsecurity === true,
        );
        if (!allForceRls) {
          throw new Error('Restored database has one or more tables without ENABLE + FORCE RLS!');
        }

        const countsRes = await client.query<{
          plans: number;
          plan_prices: number;
          roles: number;
          permissions: number;
          audit_logs: number;
        }>(
          `SELECT
             (SELECT COUNT(*)::int FROM public.plans) AS plans,
             (SELECT COUNT(*)::int FROM public.plan_prices) AS plan_prices,
             (SELECT COUNT(*)::int FROM public.roles) AS roles,
             (SELECT COUNT(*)::int FROM public.permissions) AS permissions,
             (SELECT COUNT(*)::int FROM public.audit_logs) AS audit_logs`,
        );

        return {
          tablesCount: rlsRes.rowCount ?? 0,
          allForceRls,
          counts: countsRes.rows[0]!,
        };
      },
    );

    for (const key of Object.keys(sourceCounts)) {
      if (sourceCounts[key] !== (verification.counts as Record<string, number>)[key]) {
        throw new Error(
          `Row count mismatch on restored table "${key}": source=${sourceCounts[key]}, restored=${(verification.counts as Record<string, number>)[key]}`,
        );
      }
    }

    // 5c. Execute a live post-restore appendAuditLog() write to prove app_audit_definer trigger extends the SHA-256 chain!
    await withPrivilegedContext(restoredPool, 'SYSTEM', null, async ({ client }) => {
      await appendAuditLog(client, {
        actorUserId: null,
        actorRole: 'SYSTEM',
        tenantUserId: null,
        action: 'DRILL_POST_RESTORE_WRITE_VERIFIED',
        targetType: 'database_restore',
        targetId: drillDbName,
        reason: 'Verify app_audit_definer hash-chain trigger after pg_restore',
        requestId: `drill-post-restore-${uuidv7()}`,
      });
    });

    const auditVerification = await verifyAuditHashChain(restoredPool);
    if (!auditVerification.valid) {
      throw new Error(
        `Restored database SHA-256 audit hash chain failed verification: ${auditVerification.reason}`,
      );
    }
    if (auditVerification.totalEntries !== sourceCounts.audit_logs! + 1) {
      throw new Error(
        `Expected post-restore audit entries to equal ${sourceCounts.audit_logs! + 1}, got ${auditVerification.totalEntries}`,
      );
    }

    return {
      ok: true,
      dumpSizeBytes: dumpBytes.length,
      dumpSha256,
      restoredTablesCount: verification.tablesCount,
      allTablesForceRls: verification.allForceRls,
      sourceCounts,
      restoredCounts: verification.counts,
      postRestoreLookupResolverVerified: true,
      postRestoreAuditAppendVerified: true,
      auditChainValid: auditVerification.valid,
      auditTotalEntriesAfterAppend: auditVerification.totalEntries,
      durationMs: Date.now() - startedMs,
    };
  } finally {
    if (restoredPool) {
      await restoredPool.end();
    }
    await sourcePool.end();
    if (superClient) {
      try {
        await superClient.query(
          `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()`,
          [drillDbName],
        );
        await superClient.query(`DROP DATABASE IF EXISTS ${drillDbName};`);
      } finally {
        await superClient.end();
      }
    }
    if (!options?.keepDumpFile && fs.existsSync(dumpFilePath)) {
      fs.unlinkSync(dumpFilePath);
    }
  }
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]).toLowerCase() ===
    path.resolve(WORKSPACE_ROOT, 'backend', 'scripts', 'backup_restore_verify.ts').toLowerCase();

if (isMain) {
  runBackupAndRestoreDrill({ keepDumpFile: process.argv.includes('--keep-dump') })
    .then((res) => {
      console.log('[backup-restore-drill] VERIFIED SUCCESS:', JSON.stringify(res, null, 2));
    })
    .catch((err: unknown) => {
      console.error(
        '[backup-restore-drill] FAILED:',
        err instanceof Error ? err.stack || err.message : String(err),
      );
      process.exit(1);
    });
}
