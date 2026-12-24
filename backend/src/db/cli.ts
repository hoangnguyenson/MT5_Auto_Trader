import { ensureLocalPg16 } from '../../scripts/ensure_local_pg16.ts';
import { verifyAuditHashChain } from './audit.ts';
import { createAppDatabasePool, withPrivilegedContext } from './client.ts';
import { seedCommodityDomain } from './commodity_seed.ts';
import { runCommodityMigrations, runMigrations } from './migrate.ts';
import {
  assertRuntimePoolLeastPrivilege,
  bootstrapDatabaseIfConfigured,
  shouldAutoBootstrapDatabase,
} from './railway_bootstrap.ts';
import { CANONICAL_41_TABLES } from './schema/index.ts';
import { seedDatabase } from './seed.ts';

async function verifyDatabasePosture(connectionString?: string) {
  const pool = createAppDatabasePool(connectionString);
  try {
    await assertRuntimePoolLeastPrivilege(pool);
    const report = await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const roleRes = await client.query<{
        rolname: string;
        rolsuper: boolean;
        rolbypassrls: boolean;
        rolinherit: boolean;
      }>(
        `SELECT rolname, rolsuper, rolbypassrls, rolinherit
           FROM pg_roles
          WHERE rolname IN ('app_migrator', 'app_login', 'app_rw', 'app_audit_definer', 'app_lookup_definer')
          ORDER BY rolname`,
      );

      const tablesRes = await client.query<{
        relname: string;
        relrowsecurity: boolean;
        relforcerowsecurity: boolean;
      }>(
        `SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
           FROM pg_class AS c
           JOIN pg_namespace AS n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public'
            AND c.relkind = 'r'
            AND c.relname <> 'schema_migrations'
          ORDER BY c.relname`,
      );

      return { roles: roleRes.rows, tables: tablesRes.rows };
    });

    const actualTableNames = new Set(report.tables.map((t) => t.relname));
    const missingTables = CANONICAL_41_TABLES.filter((t) => !actualTableNames.has(t));
    if (missingTables.length > 0) {
      throw new Error(`Missing canonical tables: ${missingTables.join(', ')}`);
    }

    const unforced = report.tables.filter((t) => !t.relrowsecurity || !t.relforcerowsecurity);
    if (unforced.length > 0) {
      throw new Error(
        `Tables missing ENABLE + FORCE ROW LEVEL SECURITY: ${unforced.map((t) => t.relname).join(', ')}`,
      );
    }

    const appLoginRole = report.roles.find((r) => r.rolname === 'app_login');
    if (!appLoginRole || appLoginRole.rolsuper || appLoginRole.rolbypassrls) {
      throw new Error('app_login MUST be NOSUPERUSER and NOBYPASSRLS');
    }

    const chain = await verifyAuditHashChain(pool);
    if (!chain.valid) {
      throw new Error(`Audit hash chain invalid: ${chain.reason}`);
    }

    console.log(
      `[db:verify] OK — ${report.tables.length} canonical tables verified (100% ENABLE + FORCE RLS), app_login is NOBYPASSRLS, audit chain valid (${chain.totalEntries} entries).`,
    );
  } finally {
    await pool.end();
  }
}

async function main() {
  const cmd = process.argv[2] ?? 'init';
  await ensureLocalPg16();

  if (cmd === 'bootstrap') {
    const out = await bootstrapDatabaseIfConfigured({ force: true });
    console.log('[db:bootstrap]', {
      bootstrapped: out.bootstrapped,
      reason: out.reason,
      appliedMigrations: out.appliedMigrations,
      skippedMigrations: out.skippedMigrations,
      seedSummary: out.seedSummary,
      promotedSuperAdminEmail: out.promotedSuperAdminEmail,
    });
    return;
  }

  let runtimeUrl: string | undefined;
  if (shouldAutoBootstrapDatabase()) {
    const boot = await bootstrapDatabaseIfConfigured();
    runtimeUrl = boot.runtimeDatabaseUrl;
  }

  if (cmd === 'migrate') {
    const res = await runMigrations();
    console.log('[db:migrate]', res);
  } else if (cmd === 'migrate:commodity') {
    const res = await runCommodityMigrations();
    console.log('[db:migrate:commodity]', res);
  } else if (cmd === 'seed') {
    const pool = createAppDatabasePool(runtimeUrl);
    try {
      const summary = await seedDatabase(pool);
      console.log('[db:seed]', summary);
    } finally {
      await pool.end();
    }
  } else if (cmd === 'seed:commodity') {
    const pool = createAppDatabasePool(runtimeUrl);
    try {
      await seedDatabase(pool);
      const summary = await seedCommodityDomain(pool);
      console.log('[db:seed:commodity]', summary);
    } finally {
      await pool.end();
    }
  } else if (cmd === 'init') {
    if (!runtimeUrl) {
      const mig = await runMigrations();
      console.log('[db:migrate]', mig);
    }
    const pool = createAppDatabasePool(runtimeUrl);
    try {
      const summary = await seedDatabase(pool);
      console.log('[db:seed]', summary);
    } finally {
      await pool.end();
    }
    await verifyDatabasePosture(runtimeUrl);
  } else if (cmd === 'verify') {
    await verifyDatabasePosture(runtimeUrl);
  } else {
    throw new Error(
      `Unknown command "${cmd}". Expected migrate | seed | init | verify | bootstrap.`,
    );
  }
}

main().catch((err: unknown) => {
  console.error('[db:cli] FAILED:', err instanceof Error ? err.message : String(err));
  process.exit(1);
});
