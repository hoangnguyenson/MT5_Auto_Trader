import pg from 'pg';
import request from 'supertest';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { ensureLocalPg16 } from '../scripts/ensure_local_pg16.ts';
import { createApp } from '../src/app.ts';
import {
  clearCapturedOutboxForTest,
  getCapturedOutboxForTest,
} from '../src/common/mail_outbox.ts';
import { getDatabaseEnv, loadBackendEnv } from '../src/config/env.ts';
import { verifyAuditHashChain } from '../src/db/audit.ts';
import { createAppDatabasePool, withPrivilegedContext } from '../src/db/client.ts';
import { buildPgConnectionConfig } from '../src/db/connection_options.ts';
import {
  assertRuntimePoolLeastPrivilege,
  bootstrapDatabaseIfConfigured,
} from '../src/db/railway_bootstrap.ts';
import { uuidv7 } from '../src/db/schema/utils.ts';

const RAILWAY_SIM_DB = 'mt5_saas_railway_sim_test';

describe('Railway 1-Click PostgreSQL 16 Auto-Bootstrap (5-Role FORCE RLS + Non-Superuser Runtime Switch)', () => {
  let pgHost = '127.0.0.1';
  let pgPort = 55432;
  let originalMigratorPw = '';
  let originalLoginPw = '';
  let founderVerifyToken = '';

  beforeAll(async () => {
    await ensureLocalPg16();
    loadBackendEnv();
    const env = getDatabaseEnv();

    const migUrl = new URL(env.migrationDatabaseUrl);
    const appUrl = new URL(env.appDatabaseUrl);
    pgHost = migUrl.hostname;
    pgPort = Number(migUrl.port || 55432);
    originalMigratorPw = decodeURIComponent(migUrl.password);
    originalLoginPw = decodeURIComponent(appUrl.password);

    const superClient = new pg.Client({
      host: pgHost,
      port: pgPort,
      user: 'postgres',
      database: 'postgres',
    });
    await superClient.connect();
    try {
      await superClient.query(
        `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()`,
        [RAILWAY_SIM_DB],
      );
      await superClient.query(`DROP DATABASE IF EXISTS ${RAILWAY_SIM_DB};`);
      // Provision a completely blank database owned by postgres (exact initial state of Railway Managed PostgreSQL)
      await superClient.query(`CREATE DATABASE ${RAILWAY_SIM_DB} OWNER postgres ENCODING 'UTF8';`);
    } finally {
      await superClient.end();
    }
  }, 45_000);

  afterAll(async () => {
    const superClient = new pg.Client({
      host: pgHost,
      port: pgPort,
      user: 'postgres',
      database: 'postgres',
    });
    await superClient.connect();
    try {
      // Restore cluster-wide local dev role passwords so other local suites using .env.local remain synced
      if (originalMigratorPw) {
        await superClient.query(`SELECT pg_catalog.set_config('restore.mig_pw', $1, false)`, [
          originalMigratorPw,
        ]);
        await superClient.query(`
          DO $$
          BEGIN
            EXECUTE format('ALTER ROLE app_migrator WITH LOGIN PASSWORD %L', pg_catalog.current_setting('restore.mig_pw'));
          END $$;
        `);
      }
      if (originalLoginPw) {
        await superClient.query(`SELECT pg_catalog.set_config('restore.app_pw', $1, false)`, [
          originalLoginPw,
        ]);
        await superClient.query(`
          DO $$
          BEGIN
            EXECUTE format('ALTER ROLE app_login WITH LOGIN PASSWORD %L', pg_catalog.current_setting('restore.app_pw'));
          END $$;
        `);
      }

      await superClient.query(
        `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()`,
        [RAILWAY_SIM_DB],
      );
      await superClient.query(`DROP DATABASE IF EXISTS ${RAILWAY_SIM_DB};`);
    } finally {
      await superClient.end();
    }
  });

  it('01. enforces production entropy & explicit TLS verification guards, cold-bootstraps an empty Railway DB, and keeps derived role credentials stable across internal/proxy hostnames', async () => {
    // 1. Weak/placeholder production secrets must fail closed before role derivation
    await expect(
      bootstrapDatabaseIfConfigured({
        env: {
          NODE_ENV: 'production',
          RAILWAY_ENVIRONMENT: 'production',
          DATABASE_URL: `postgresql://postgres@${pgHost}:${pgPort}/${RAILWAY_SIM_DB}`,
          TOTP_AES256_KEY_HEX: 'REPLACE_WITH_64_HEX_CHAR_RANDOM_256_BIT_KEY_PLACEHOLDER_STRING!!',
          APP_LOGIN_PASSWORD: 'StrongOnlyOneRolePassword#2026',
        },
      }),
    ).rejects.toThrow(/Production cloud DB auto-bootstrap requires/);

    // 2. Explicit DATABASE_SSL_REJECT_UNAUTHORIZED=true on Railway must NOT be downgraded to false
    const strictTlsCfg = buildPgConnectionConfig(
      'postgresql://app_login:pw@monorail.proxy.rlwy.net:12345/railway?sslmode=require',
      {
        RAILWAY_ENVIRONMENT: 'production',
        DATABASE_SSL: 'require',
        DATABASE_SSL_REJECT_UNAUTHORIZED: 'true',
      },
    );
    expect(strictTlsCfg.ssl).toEqual({ rejectUnauthorized: true });

    const defaultRailwayProxyTls = buildPgConnectionConfig(
      'postgresql://app_login:pw@monorail.proxy.rlwy.net:12345/railway?sslmode=require',
      {
        RAILWAY_ENVIRONMENT: 'production',
      },
    );
    expect(defaultRailwayProxyTls.ssl).toEqual({ rejectUnauthorized: false });

    // 3. Cold bootstrap from blank Railway database
    const simulatedRailwayEnv: NodeJS.ProcessEnv = {
      NODE_ENV: 'production',
      RAILWAY_ENVIRONMENT: 'production',
      RAILWAY_PROJECT_ID: 'proj_railway_sim_01',
      DATABASE_URL: `postgresql://postgres@${pgHost}:${pgPort}/${RAILWAY_SIM_DB}`,
      TOTP_AES256_KEY_HEX: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
    };

    const firstBoot = await bootstrapDatabaseIfConfigured({ env: simulatedRailwayEnv });
    expect(firstBoot.bootstrapped).toBe(true);
    expect(firstBoot.reason).toBe('CLOUD_5_ROLE_RLS_BOOTSTRAPPED');
    expect(firstBoot.appliedMigrations).toEqual([
      '0001_initial_foundation.sql',
      '0002_triggers_roles_and_rls.sql',
    ]);
    expect(firstBoot.seedSummary?.plansCount).toBe(3);
    expect(firstBoot.seedSummary?.planPricesCount).toBe(34);

    // Runtime URL MUST connect as `app_login` (never `postgres`) with a 64-hex derived password
    const parsedRuntime = new URL(firstBoot.runtimeDatabaseUrl);
    expect(decodeURIComponent(parsedRuntime.username)).toBe('app_login');
    const internalDerivedPw = decodeURIComponent(parsedRuntime.password);
    expect(internalDerivedPw).toMatch(/^[0-9a-f]{64}$/);

    // Keep live runtimePool open while simulating an external `railway run` over a different hostname (`localhost` vs `127.0.0.1`)
    const runtimePool = createAppDatabasePool(firstBoot.runtimeDatabaseUrl, 6, simulatedRailwayEnv);
    try {
      await assertRuntimePoolLeastPrivilege(runtimePool);

      const proxyHostBoot = await bootstrapDatabaseIfConfigured({
        env: {
          ...simulatedRailwayEnv,
          DATABASE_URL: `postgresql://postgres@localhost:${pgPort}/${RAILWAY_SIM_DB}`,
        },
      });
      const proxyDerivedPw = decodeURIComponent(new URL(proxyHostBoot.runtimeDatabaseUrl).password);
      expect(proxyDerivedPw).toBe(internalDerivedPw);

      // Existing runtimePool MUST continue opening fresh connections without 28P01 auth failure!
      const app = createApp({ pool: runtimePool });
      const ready = await request(app).get('/health/ready');
      expect(ready.status).toBe(200);
      expect(ready.body.status).toBe('READY');

      const plans = await request(app).get('/api/v1/plans');
      expect(plans.status).toBe(200);
      expect(plans.body.data.plans.length).toBe(3);

      // Register founder account (initially PENDING_VERIFICATION)
      clearCapturedOutboxForTest();
      const reg = await request(app).post('/api/v1/auth/register').send({
        email: 'founder.railway@aurafx.io',
        password: 'RailwayFounder#2026!Pass',
        fullName: 'Railway Founder',
        countryCode: 'VN',
        preferredCurrency: 'VND',
        acceptRiskDisclosure: true,
      });
      expect(reg.status).toBe(201);
      founderVerifyToken = getCapturedOutboxForTest(
        'founder.railway@aurafx.io',
        'EMAIL_VERIFICATION',
      )[0]!.ephemeralTestVariables!.token!;
      expect(founderVerifyToken.length).toBeGreaterThan(20);
    } finally {
      await runtimePool.end();
    }
  });

  it('02. blocks unverified INITIAL_SUPER_ADMIN_EMAIL squatting, promotes once verified, and prevents silent re-escalation after demotion when another SUPER_ADMIN exists', async () => {
    const redeployEnv: NodeJS.ProcessEnv = {
      NODE_ENV: 'production',
      RAILWAY_ENVIRONMENT: 'production',
      RAILWAY_PROJECT_ID: 'proj_railway_sim_01',
      DATABASE_URL: `postgresql://postgres@${pgHost}:${pgPort}/${RAILWAY_SIM_DB}`,
      TOTP_AES256_KEY_HEX: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
      INITIAL_SUPER_ADMIN_EMAIL: 'founder.railway@aurafx.io',
    };

    // 1. Unverified (`PENDING_VERIFICATION`) account MUST NOT be promoted!
    const unverifiedBoot = await bootstrapDatabaseIfConfigured({ env: redeployEnv });
    expect(unverifiedBoot.promotedSuperAdminEmail).toBeNull();

    const runtimePool = createAppDatabasePool(unverifiedBoot.runtimeDatabaseUrl, 4, redeployEnv);
    try {
      const app = createApp({ pool: runtimePool });

      // 2. Founder verifies email -> status transitions to ACTIVE
      const ver = await request(app)
        .post('/api/v1/auth/verify-email')
        .send({ token: founderVerifyToken });
      expect(ver.status).toBe(200);

      // 3. Next boot promotes the verified ACTIVE founder (since 0 active SUPER_ADMINs exist yet)
      const verifiedBoot = await bootstrapDatabaseIfConfigured({ env: redeployEnv });
      expect(verifiedBoot.promotedSuperAdminEmail).toBe('founder.railway@aurafx.io');

      // 4. Add a second active SUPER_ADMIN (`co.founder@aurafx.io`), then demote `founder.railway@aurafx.io`
      clearCapturedOutboxForTest();
      const regCo = await request(app).post('/api/v1/auth/register').send({
        email: 'co.founder@aurafx.io',
        password: 'CoFounder#2026!Strong',
        fullName: 'Co Founder',
        countryCode: 'US',
        preferredCurrency: 'USD',
        acceptRiskDisclosure: true,
      });
      expect(regCo.status).toBe(201);
      const coUserId = regCo.body.data.userId as string;
      const coToken = getCapturedOutboxForTest('co.founder@aurafx.io', 'EMAIL_VERIFICATION')[0]!
        .ephemeralTestVariables!.token!;
      await request(app).post('/api/v1/auth/verify-email').send({ token: coToken });

      await withPrivilegedContext(runtimePool, 'SYSTEM', null, async ({ client }) => {
        const roleRes = await client.query<{ id: string }>(
          `SELECT id FROM public.roles WHERE code = 'SUPER_ADMIN'`,
        );
        const superRoleId = roleRes.rows[0]!.id;
        await client.query(
          `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
           VALUES ($1, $2, $3, 'Second active super admin')`,
          [uuidv7(), coUserId, superRoleId],
        );
        // Simulate incident demotion of original founder
        await client.query(
          `DELETE FROM public.user_roles
            WHERE role_id = $1
              AND user_id = (SELECT id FROM public.users WHERE email = 'founder.railway@aurafx.io')`,
          [superRoleId],
        );
      });

      // 5. Subsequent container restart MUST NOT silently re-grant SUPER_ADMIN to the demoted founder!
      const postDemotionBoot = await bootstrapDatabaseIfConfigured({ env: redeployEnv });
      expect(postDemotionBoot.promotedSuperAdminEmail).toBeNull();

      const checkAfterRestart = await withPrivilegedContext(
        runtimePool,
        'SYSTEM',
        null,
        async ({ client }) => {
          const r = await client.query<{ code: string }>(
            `SELECT rl.code
               FROM public.user_roles ur
               JOIN public.users u ON u.id = ur.user_id
               JOIN public.roles rl ON rl.id = ur.role_id
              WHERE u.email = 'founder.railway@aurafx.io'`,
          );
          const a = await client.query<{ cnt: number }>(
            `SELECT COUNT(*)::int AS cnt
               FROM public.audit_logs
              WHERE action = 'CLOUD_BOOTSTRAP_PROMOTE_SUPER_ADMIN'`,
          );
          return {
            founderRoles: r.rows.map((x) => x.code),
            promoteAuditCount: a.rows[0]!.cnt,
          };
        },
      );
      expect(checkAfterRestart.founderRoles).not.toContain('SUPER_ADMIN');
      expect(checkAfterRestart.promoteAuditCount).toBe(1);

      const chain = await verifyAuditHashChain(runtimePool);
      expect(chain.valid).toBe(true);
    } finally {
      await runtimePool.end();
    }
  });
});
