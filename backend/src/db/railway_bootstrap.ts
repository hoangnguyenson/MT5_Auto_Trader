import crypto from 'node:crypto';
import pg from 'pg';
import { logger } from '../common/logger.ts';
import { appendAuditLog, verifyAuditHashChain } from './audit.ts';
import { createAppDatabasePool, withPrivilegedContext } from './client.ts';
import { buildPgConnectionConfig } from './connection_options.ts';
import { runMigrations } from './migrate.ts';
import { CANONICAL_41_TABLES, uuidv7 } from './schema/index.ts';
import { seedDatabase, type SeedSummary } from './seed.ts';

const RAILWAY_BOOTSTRAP_ADVISORY_LOCK_ID = 2026121588;

export interface CloudBootstrapResult {
  bootstrapped: boolean;
  reason: string;
  runtimeDatabaseUrl: string;
  appliedMigrations: string[];
  skippedMigrations: string[];
  seedSummary: SeedSummary | null;
  promotedSuperAdminEmail: string | null;
}

export function shouldAutoBootstrapDatabase(env: NodeJS.ProcessEnv = process.env): boolean {
  const flag = (env.AUTO_BOOTSTRAP_DB ?? '').trim().toLowerCase();
  if (flag === 'false' || flag === '0') {
    return false;
  }
  if (flag === 'true' || flag === '1') {
    return true;
  }
  if ((env.BOOTSTRAP_DATABASE_URL ?? '').trim().length > 0) {
    return true;
  }
  if (
    Boolean((env.RAILWAY_ENVIRONMENT ?? '').trim() || (env.RAILWAY_PROJECT_ID ?? '').trim())
  ) {
    return true;
  }
  return false;
}

function isStrongNonPlaceholderSecret(val: string | undefined, minLen = 16): boolean {
  const trimmed = (val ?? '').trim();
  if (trimmed.length < minLen) return false;
  const upper = trimmed.toUpperCase();
  if (upper.includes('CHANGE_ME') || upper.includes('REPLACE_WITH')) return false;
  return true;
}

function deriveDeterministicRolePassword(
  masterMaterial: string,
  roleLabel: 'app_migrator' | 'app_login',
): string {
  return crypto
    .createHmac('sha256', masterMaterial)
    .update(`aurafx-railway-db-role:${roleLabel}:v1`, 'utf8')
    .digest('hex');
}

function extractUrlPasswordIfUserMatches(rawUrl: string | undefined, expectedUser: string): string {
  if (!rawUrl) return '';
  try {
    const parsed = new URL(rawUrl);
    if (decodeURIComponent(parsed.username) === expectedUser && parsed.password) {
      return decodeURIComponent(parsed.password);
    }
  } catch {
    // Ignore malformed optional URL
  }
  return '';
}

function buildRoleScopedUrl(baseUrl: string, username: string, password: string): string {
  const parsed = new URL(baseUrl);
  parsed.username = encodeURIComponent(username);
  parsed.password = encodeURIComponent(password);
  return parsed.toString();
}

/**
 * Asserts that a live runtime `pg.Pool` authenticates strictly as a non-superuser,
 * `NOBYPASSRLS` role (`app_login`) and that direct queries without `SET LOCAL ROLE app_rw`
 * are denied (`42501`).
 */
export async function assertRuntimePoolLeastPrivilege(pool: pg.Pool): Promise<void> {
  const conn = await pool.connect();
  try {
    const roleCheck = await conn.query<{
      current_user: string;
      rolsuper: boolean;
      rolbypassrls: boolean;
    }>(
      `SELECT current_user, r.rolsuper, r.rolbypassrls
         FROM pg_roles r
        WHERE r.rolname = current_user`,
    );
    const row = roleCheck.rows[0];
    if (!row) {
      throw new Error('Unable to inspect runtime PostgreSQL login role.');
    }
    if (row.rolsuper || row.rolbypassrls) {
      throw new Error(
        `SECURITY VIOLATION: Runtime database pool connected as privileged role "${row.current_user}" (rolsuper=${row.rolsuper}, rolbypassrls=${row.rolbypassrls}). Runtime API must run strictly as NOBYPASSRLS app_login.`,
      );
    }

    let rawDenied = false;
    try {
      await conn.query('SELECT 1 FROM public.plans LIMIT 1');
    } catch (err: unknown) {
      const sqlCode = (err as { code?: string }).code;
      if (sqlCode === '42501') {
        rawDenied = true;
      } else {
        throw err;
      }
    }
    if (!rawDenied) {
      throw new Error(
        `SECURITY VIOLATION: Runtime login role "${row.current_user}" was able to query public.plans directly without SET LOCAL ROLE app_rw!`,
      );
    }
  } finally {
    conn.release();
  }
}

/**
 * Automatically bootstraps a fresh or existing Railway / Cloud PostgreSQL 16 instance:
 * 1. Connects temporarily using `BOOTSTRAP_DATABASE_URL` (or Railway's `${{Postgres.DATABASE_URL}}` superuser URL)
 *    under a cluster-wide advisory lock (`pg_advisory_lock`).
 * 2. Idempotently provisions the 5 least-privilege roles (`app_migrator`, `app_rw`, `app_login`,
 *    `app_audit_definer`, `app_lookup_definer`), `pgcrypto`, and `SCHEMA public` ownership.
 * 3. Runs reproducible SQL migrations (`0001`, `0002`) strictly as `app_migrator`.
 * 4. Immediately closes the superuser connection, scrubs superuser env vars, constructs the non-superuser
 *    `app_login` runtime URL, seeds the plan/RBAC catalog idempotently, safely promotes a verified
 *    `INITIAL_SUPER_ADMIN_EMAIL` ONLY when zero active `SUPER_ADMIN` accounts exist, and verifies `41`-table `FORCE RLS`.
 */
export async function bootstrapDatabaseIfConfigured(options?: {
  env?: NodeJS.ProcessEnv;
  force?: boolean;
}): Promise<CloudBootstrapResult> {
  const env = options?.env ?? process.env;
  const rawDatabaseUrl = (env.DATABASE_URL ?? '').trim();

  if (!options?.force && !shouldAutoBootstrapDatabase(env)) {
    if (!rawDatabaseUrl) {
      throw new Error('Missing DATABASE_URL.');
    }
    return {
      bootstrapped: false,
      reason: 'AUTO_BOOTSTRAP_DISABLED',
      runtimeDatabaseUrl: rawDatabaseUrl,
      appliedMigrations: [],
      skippedMigrations: [],
      seedSummary: null,
      promotedSuperAdminEmail: null,
    };
  }

  const bootstrapSourceUrl = (
    env.BOOTSTRAP_DATABASE_URL ||
    env.POSTGRES_URL ||
    rawDatabaseUrl
  ).trim();

  if (!bootstrapSourceUrl) {
    throw new Error(
      'Railway/Cloud DB auto-bootstrap requires BOOTSTRAP_DATABASE_URL or DATABASE_URL.',
    );
  }

  const parsedBootstrap = new URL(bootstrapSourceUrl);
  const bootstrapUser = decodeURIComponent(parsedBootstrap.username);
  const bootstrapPassword = decodeURIComponent(parsedBootstrap.password);
  const dbName = parsedBootstrap.pathname.replace(/^\//, '');

  // If the only URL provided is already the restricted `app_login` role (no superuser bootstrap URL),
  // skip superuser role DDL and run idempotent seed + posture verification directly.
  if (bootstrapUser === 'app_login' && !(env.BOOTSTRAP_DATABASE_URL ?? '').trim()) {
    const verifyPool = createAppDatabasePool(bootstrapSourceUrl, 4, env);
    try {
      await assertRuntimePoolLeastPrivilege(verifyPool);
      const seedSummary = await seedDatabase(verifyPool);
      return {
        bootstrapped: true,
        reason: 'ALREADY_USING_APP_LOGIN_ROLE',
        runtimeDatabaseUrl: bootstrapSourceUrl,
        appliedMigrations: [],
        skippedMigrations: [],
        seedSummary,
        promotedSuperAdminEmail: null,
      };
    } finally {
      await verifyPool.end();
    }
  }

  const totpKeyHex = (env.TOTP_AES256_KEY_HEX ?? '').trim();
  const hasExplicitRolePasswords =
    isStrongNonPlaceholderSecret(env.APP_LOGIN_PASSWORD, 16) &&
    isStrongNonPlaceholderSecret(env.APP_MIGRATOR_PASSWORD, 16);
  const hasStrongBootstrapPw = isStrongNonPlaceholderSecret(bootstrapPassword, 16);
  const hasValidTotpHex = /^[0-9a-f]{64}$/i.test(totpKeyHex);

  if (
    env.NODE_ENV === 'production' &&
    !hasExplicitRolePasswords &&
    !hasStrongBootstrapPw &&
    !hasValidTotpHex
  ) {
    throw new Error(
      'Production cloud DB auto-bootstrap requires strong APP_LOGIN_PASSWORD + APP_MIGRATOR_PASSWORD (>=16 chars), a strong PostgreSQL bootstrap password (>=16 chars), or a valid 64-hex TOTP_AES256_KEY_HEX.',
    );
  }

  // Hostname-independent derivation so Railway internal WireGuard (`postgres.railway.internal`) and
  // external `railway run` TCP proxy (`*.proxy.rlwy.net`) derive identical role credentials without live outage.
  const masterDerivationMaterial = `${totpKeyHex.toLowerCase()}:${bootstrapPassword}:${dbName}`;
  const migratorPassword =
    (env.APP_MIGRATOR_PASSWORD ?? '').trim() ||
    extractUrlPasswordIfUserMatches(env.MIGRATION_DATABASE_URL, 'app_migrator') ||
    deriveDeterministicRolePassword(masterDerivationMaterial, 'app_migrator');

  const appLoginPassword =
    (env.APP_LOGIN_PASSWORD ?? '').trim() ||
    extractUrlPasswordIfUserMatches(rawDatabaseUrl, 'app_login') ||
    deriveDeterministicRolePassword(masterDerivationMaterial, 'app_login');

  const superClient = new pg.Client(buildPgConnectionConfig(bootstrapSourceUrl, env));
  await superClient.connect();
  let lockAcquired = false;

  try {
    await superClient.query('SELECT pg_catalog.pg_advisory_lock($1)', [
      RAILWAY_BOOTSTRAP_ADVISORY_LOCK_ID,
    ]);
    lockAcquired = true;

    logger.info('Starting Railway/Cloud PostgreSQL 16 5-role RLS auto-bootstrap', {
      host: parsedBootstrap.hostname,
      port: parsedBootstrap.port || '5432',
      database: dbName,
      bootstrapRole: bootstrapUser,
    });

    await superClient.query(
      `SELECT
         pg_catalog.set_config('bootstrap.migrator_pw', $1, false),
         pg_catalog.set_config('bootstrap.login_pw', $2, false)`,
      [migratorPassword, appLoginPassword],
    );

    await superClient.query(`
      DO $$
      DECLARE
        v_migrator_pw TEXT := pg_catalog.current_setting('bootstrap.migrator_pw');
        v_login_pw TEXT := pg_catalog.current_setting('bootstrap.login_pw');
      BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_migrator') THEN
          EXECUTE format(
            'CREATE ROLE app_migrator LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
            v_migrator_pw
          );
        ELSE
          EXECUTE format(
            'ALTER ROLE app_migrator WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
            v_migrator_pw
          );
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_rw') THEN
          CREATE ROLE app_rw NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_login') THEN
          EXECUTE format(
            'CREATE ROLE app_login LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
            v_login_pw
          );
        ELSE
          EXECUTE format(
            'ALTER ROLE app_login WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
            v_login_pw
          );
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_audit_definer') THEN
          CREATE ROLE app_audit_definer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT BYPASSRLS;
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_lookup_definer') THEN
          CREATE ROLE app_lookup_definer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT BYPASSRLS;
        END IF;
      END
      $$;

      GRANT app_rw TO app_login;
      GRANT app_audit_definer TO app_migrator;
      GRANT app_lookup_definer TO app_migrator;

      CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;
      ALTER SCHEMA public OWNER TO app_migrator;
      REVOKE ALL ON SCHEMA public FROM PUBLIC;
      GRANT ALL ON SCHEMA public TO app_migrator;
      GRANT USAGE ON SCHEMA public TO app_rw, app_audit_definer, app_lookup_definer;

      GRANT EXECUTE ON FUNCTION public.digest(bytea, text) TO app_rw, app_audit_definer;
      GRANT EXECUTE ON FUNCTION public.digest(text, text) TO app_rw, app_audit_definer;
    `);

    try {
      const safeDbIdent = `"${dbName.replace(/"/g, '""')}"`;
      await superClient.query(`ALTER DATABASE ${safeDbIdent} OWNER TO app_migrator;`);
    } catch {
      // Some managed PostgreSQL clouds restrict ALTER DATABASE OWNER while permitting ALTER SCHEMA public OWNER; schema ownership is sufficient.
    }

    // Run reproducible SQL migrations strictly as non-superuser `app_migrator` while holding advisory lock
    const migratorUrl = buildRoleScopedUrl(bootstrapSourceUrl, 'app_migrator', migratorPassword);
    const migrationOutcome = await runMigrations(migratorUrl, env);

    const runtimeAppLoginUrl = buildRoleScopedUrl(
      bootstrapSourceUrl,
      'app_login',
      appLoginPassword,
    );

    const bootstrapVerifyPool = createAppDatabasePool(runtimeAppLoginUrl, 4, env);
    let seedSummary: SeedSummary | null = null;
    let promotedSuperAdminEmail: string | null = null;

    try {
      await assertRuntimePoolLeastPrivilege(bootstrapVerifyPool);
      seedSummary = await seedDatabase(bootstrapVerifyPool);

      const initialSuperAdminEmail = (env.INITIAL_SUPER_ADMIN_EMAIL ?? '').trim().toLowerCase();
      if (initialSuperAdminEmail) {
        promotedSuperAdminEmail = await withPrivilegedContext(
          bootstrapVerifyPool,
          'SYSTEM',
          null,
          async ({ client }) => {
            // Security guard (`[HIGH-RAILWAY-01]`): NEVER bootstrap-promote if ANY active SUPER_ADMIN
            // already exists (prevents silent re-escalation after incident demotion).
            const existingSuperRes = await client.query<{ cnt: number }>(
              `SELECT COUNT(*)::int AS cnt
                 FROM public.user_roles ur
                 JOIN public.roles r ON r.id = ur.role_id
                 JOIN public.users u2 ON u2.id = ur.user_id
                WHERE r.code = 'SUPER_ADMIN'
                  AND u2.status = 'ACTIVE'`,
            );
            if ((existingSuperRes.rows[0]?.cnt ?? 0) > 0) {
              return null;
            }

            // Require email ownership proof (`status = 'ACTIVE' AND email_verified_at IS NOT NULL`)
            // before granting SUPER_ADMIN (prevents unverified founder email squatting).
            const uRes = await client.query<{
              id: string;
              email: string;
              status: string;
              email_verified_at: Date | null;
            }>(
              `SELECT id, email, status, email_verified_at
                 FROM public.users
                WHERE lower(email) = $1
                LIMIT 1`,
              [initialSuperAdminEmail],
            );
            const targetUser = uRes.rows[0];
            if (!targetUser) {
              return null;
            }
            if (targetUser.status !== 'ACTIVE' || !targetUser.email_verified_at) {
              logger.warn(
                'Skipping INITIAL_SUPER_ADMIN_EMAIL promotion: user has not completed email verification or is not ACTIVE',
                { status: targetUser.status, emailVerified: Boolean(targetUser.email_verified_at) },
              );
              return null;
            }

            const rRes = await client.query<{ id: string }>(
              `SELECT id FROM public.roles WHERE code = 'SUPER_ADMIN' LIMIT 1`,
            );
            const roleId = rRes.rows[0]?.id;
            if (!roleId) {
              return null;
            }
            const ins = await client.query(
              `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
               VALUES ($1, $2, $3, 'Automated INITIAL_SUPER_ADMIN_EMAIL one-time verified founder bootstrap')
               ON CONFLICT (user_id, role_id) DO NOTHING
               RETURNING id`,
              [uuidv7(), targetUser.id, roleId],
            );
            if ((ins.rowCount ?? 0) > 0) {
              await appendAuditLog(client, {
                actorUserId: null,
                actorRole: 'SYSTEM',
                tenantUserId: targetUser.id,
                action: 'CLOUD_BOOTSTRAP_PROMOTE_SUPER_ADMIN',
                targetType: 'user',
                targetId: targetUser.id,
                reason: 'INITIAL_SUPER_ADMIN_EMAIL one-time verified founder promotion',
                requestId: `bootstrap-${uuidv7()}`,
                metadata: { promotedRole: 'SUPER_ADMIN' },
              });
            }
            return targetUser.email;
          },
        );
      }

      // Final posture check on all 41 canonical FORCE RLS tables + SHA-256 audit hash chain
      await withPrivilegedContext(bootstrapVerifyPool, 'SYSTEM', null, async ({ client }) => {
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
        const present = new Set(rlsRes.rows.map((r) => r.relname));
        const missing = CANONICAL_41_TABLES.filter((t) => !present.has(t));
        if (missing.length > 0) {
          throw new Error(`Cloud DB bootstrap missing canonical tables: ${missing.join(', ')}`);
        }
        const unforced = rlsRes.rows.filter((r) => !r.relrowsecurity || !r.relforcerowsecurity);
        if (unforced.length > 0) {
          throw new Error(
            `Cloud DB bootstrap tables missing ENABLE + FORCE RLS: ${unforced.map((r) => r.relname).join(', ')}`,
          );
        }
      });

      const chain = await verifyAuditHashChain(bootstrapVerifyPool);
      if (!chain.valid) {
        throw new Error(`Cloud DB bootstrap audit hash chain invalid: ${chain.reason}`);
      }
    } finally {
      await bootstrapVerifyPool.end();
    }

    // Scrub privileged bootstrap URLs from in-memory process.env so runtime code only sees app_login
    if (env === process.env) {
      process.env.DATABASE_URL = runtimeAppLoginUrl;
      delete process.env.BOOTSTRAP_DATABASE_URL;
      delete process.env.POSTGRES_URL;
    }

    logger.info('Railway/Cloud PostgreSQL 16 5-role RLS auto-bootstrap completed', {
      database: dbName,
      runtimeRole: 'app_login (NOSUPERUSER, NOBYPASSRLS)',
      appliedMigrationsCount: migrationOutcome.applied.length,
      skippedMigrationsCount: migrationOutcome.skipped.length,
      promotedSuperAdmin: Boolean(promotedSuperAdminEmail),
    });

    return {
      bootstrapped: true,
      reason: 'CLOUD_5_ROLE_RLS_BOOTSTRAPPED',
      runtimeDatabaseUrl: runtimeAppLoginUrl,
      appliedMigrations: migrationOutcome.applied,
      skippedMigrations: migrationOutcome.skipped,
      seedSummary,
      promotedSuperAdminEmail,
    };
  } finally {
    if (lockAcquired) {
      try {
        await superClient.query('SELECT pg_catalog.pg_advisory_unlock($1)', [
          RAILWAY_BOOTSTRAP_ADVISORY_LOCK_ID,
        ]);
      } catch {
        // Ignore unlock errors on disconnect
      }
    }
    await superClient.end();
  }
}
