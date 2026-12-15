import crypto from 'node:crypto';
import type { Express } from 'express';
import pg from 'pg';
import request from 'supertest';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { ensureLocalPg16 } from '../scripts/ensure_local_pg16.ts';
import { createApp } from '../src/app.ts';
import {
  clearCapturedOutboxForTest,
  getCapturedOutboxForTest,
} from '../src/common/mail_outbox.ts';
import { globalRateLimiter } from '../src/common/rate_limit.ts';
import { getDatabaseEnv, loadBackendEnv } from '../src/config/env.ts';
import { appendAuditLog, verifyAuditHashChain } from '../src/db/audit.ts';
import {
  createAppDatabasePool,
  withPrivilegedContext,
  withTenantContext,
} from '../src/db/client.ts';
import { rollbackAllMigrationsForTest, runMigrations } from '../src/db/migrate.ts';
import { CANONICAL_41_TABLES, uuidv7 } from '../src/db/schema/index.ts';
import { seedDatabase } from '../src/db/seed.ts';
import { CSRF_COOKIE_NAME, REFRESH_COOKIE_NAME } from '../src/middleware/csrf.ts';
import { buildAgentRequestCanonicalString } from '../src/modules/agent_gateway/agent_gateway.service.ts';
import { buildEnrollmentProofMessage } from '../src/modules/licensing/licensing.service.ts';
import { buildSignedTimestampedHmacHeader } from '../src/modules/payments/adapters.ts';
import { computeTotpCode, sha256Hex } from '../src/security/crypto.ts';

function enrollEd25519Keypair() {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  const publicKeyPem = publicKey.export({ type: 'spki', format: 'pem' }).toString().trim();
  const fingerprintSha256 = sha256Hex(publicKey.export({ type: 'spki', format: 'der' }));
  const hwidSignalHash = crypto.randomBytes(32).toString('hex');
  return { privateKey, publicKeyPem, fingerprintSha256, hwidSignalHash };
}

function signAgentHeaders(params: {
  privateKey: crypto.KeyObject;
  deviceId: string;
  accessToken?: string;
  hwidSignalHash: string;
  method: string;
  pathWithQuery: string;
  bodyObj?: Record<string, unknown>;
  timestampMsOverride?: number;
  nonceOverride?: string;
}) {
  const rawBodyStr = JSON.stringify(params.bodyObj ?? {});
  const tsMs = params.timestampMsOverride ?? Date.now();
  const nonce = params.nonceOverride ?? crypto.randomBytes(16).toString('hex');
  const canonical = buildAgentRequestCanonicalString({
    method: params.method,
    pathWithQuery: params.pathWithQuery,
    deviceId: params.deviceId,
    timestampMs: tsMs,
    nonce,
    rawBody: rawBodyStr,
  });
  const sig = crypto.sign(null, Buffer.from(canonical, 'utf8'), params.privateKey).toString('base64');
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    'X-Device-Id': params.deviceId,
    'X-Timestamp': String(tsMs),
    'X-Nonce': nonce,
    'X-Agent-Version': '3.0.0',
    'X-Signature-Ed25519': sig,
    'X-Hwid-Signal': params.hwidSignalHash,
  };
  if (params.accessToken) {
    headers.Authorization = `Bearer ${params.accessToken}`;
  }
  return { rawBodyStr, nonce, tsMs, headers };
}

function extractCookieValue(setCookieHeaders: string[] | string | undefined, name: string): string {
  const list = Array.isArray(setCookieHeaders)
    ? setCookieHeaders
    : typeof setCookieHeaders === 'string'
      ? [setCookieHeaders]
      : [];
  for (const raw of list) {
    const firstPart = raw.split(';')[0] ?? '';
    const eqIdx = firstPart.indexOf('=');
    if (eqIdx > 0 && firstPart.slice(0, eqIdx).trim() === name) {
      return decodeURIComponent(firstPart.slice(eqIdx + 1).trim());
    }
  }
  return '';
}

describe('TASK 13 — Phase 10 Comprehensive Security Validation Suite (PostgreSQL 16 FORCE RLS)', () => {
  let pool: pg.Pool;
  let app: Express;

  let aliceId = '';
  let aliceJwt = '';
  let aliceSessionId = '';
  let aliceDeviceId = '';
  let aliceDeviceToken = '';
  let aliceDeviceRefresh = '';
  let aliceDevKeys = enrollEd25519Keypair();
  let aliceMt5Id = '';
  let aliceJobId = '';

  let bobId = '';
  let bobJwt = '';

  let opsAdminId = '';
  let opsAdminUnmfaJwt = '';
  let opsAdminMfaJwt = '';

  let superAdminId = '';
  let superAdminMfaJwt = '';

  async function registerVerifyAndLogin(
    email: string,
    currency: 'VND' | 'USD',
    countryCode: string,
  ) {
    clearCapturedOutboxForTest();
    const reg = await request(app)
      .post('/api/v1/auth/register')
      .send({
        email,
        password: 'SecSuite#2026!Strong',
        fullName: email.split('@')[0],
        countryCode,
        preferredCurrency: currency,
        acceptRiskDisclosure: true,
      });
    expect(reg.status).toBe(201);
    const userId = reg.body.data.userId as string;
    const token = getCapturedOutboxForTest(email, 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    const ver = await request(app).post('/api/v1/auth/verify-email').send({ token });
    expect(ver.status).toBe(200);

    const login = await request(app).post('/api/v1/auth/login').send({
      email,
      password: 'SecSuite#2026!Strong',
    });
    expect(login.status).toBe(200);
    return {
      userId,
      jwt: login.body.data.accessToken as string,
      sessionId: login.body.data.sessionId as string,
      cookies: login.headers['set-cookie'],
    };
  }

  async function grantRoleInDb(targetUserId: string, roleCode: 'ADMIN' | 'SUPER_ADMIN') {
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const roleRes = await client.query<{ id: string }>(
        `SELECT id FROM public.roles WHERE code = $1`,
        [roleCode],
      );
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
         VALUES ($1, $2, $3, 'TASK 13 security test bootstrap')
         ON CONFLICT (user_id, role_id) DO NOTHING`,
        [uuidv7(), targetUserId, roleRes.rows[0]!.id],
      );
    });
  }

  async function enableTotpAndGetMfaJwt(jwt: string): Promise<string> {
    const setup = await request(app)
      .post('/api/v1/auth/mfa/totp/setup')
      .set('Authorization', `Bearer ${jwt}`)
      .send({});
    expect(setup.status).toBe(200);
    const code = computeTotpCode(setup.body.data.secretBase32 as string);
    const enable = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${jwt}`)
      .send({ totpCode: code });
    expect(enable.status).toBe(200);
    return enable.body.data.accessToken as string;
  }

  async function purchasePaidPlanViaSignedWebhook(jwt: string, skuCode: string, currency: 'VND' | 'USD', amountMinor: number) {
    const chk = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${jwt}`)
      .send({
        skuCode,
        providerCode: 'STRIPE',
        idempotencyKey: `sec-chk-${skuCode}-${crypto.randomBytes(6).toString('hex')}`,
        recurringConsent: false,
      });
    expect(chk.status).toBe(201);

    const whBody = JSON.stringify({
      id: `evt_sec_${crypto.randomBytes(8).toString('hex')}`,
      type: 'checkout.session.completed',
      data: {
        object: {
          id: chk.body.data.providerCheckoutRef,
          payment_intent: `pi_sec_${crypto.randomBytes(8).toString('hex')}`,
          currency,
          amount_total: amountMinor,
          metadata: { orderNumber: chk.body.data.orderNumber },
        },
      },
    });
    const sig = buildSignedTimestampedHmacHeader(whBody, process.env.STRIPE_WEBHOOK_SECRET!);
    const wh = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set('Stripe-Signature', sig)
      .send(whBody);
    expect(wh.status).toBe(200);
  }

  beforeAll(async () => {
    await ensureLocalPg16();
    loadBackendEnv();
    const env = getDatabaseEnv();
    await rollbackAllMigrationsForTest(env.testMigrationDatabaseUrl);
    await runMigrations(env.testMigrationDatabaseUrl);

    pool = createAppDatabasePool(env.testAppDatabaseUrl, 16);
    await seedDatabase(pool);
    globalRateLimiter.resetAll();

    app = createApp({
      pool,
      frontendOrigins: ['http://localhost:5173'],
      trustProxy: false,
    });

    const alice = await registerVerifyAndLogin('alice.sec@aurafx.io', 'USD', 'US');
    aliceId = alice.userId;
    aliceJwt = alice.jwt;
    aliceSessionId = alice.sessionId;
    await purchasePaidPlanViaSignedWebhook(aliceJwt, 'PRO_FIX_1M_USD', 'USD', 10000);

    // Enroll Alice's device & register an MT5 account + job for IDOR & Agent security tests
    aliceDevKeys = enrollEd25519Keypair();
    const ts = Date.now();
    const nonce = crypto.randomBytes(16).toString('hex');
    const proofSig = crypto
      .sign(
        null,
        Buffer.from(
          buildEnrollmentProofMessage({
            userId: aliceId,
            publicKeyFingerprint: aliceDevKeys.fingerprintSha256,
            hwidSignalHash: aliceDevKeys.hwidSignalHash,
            proofTimestampMs: ts,
            proofNonce: nonce,
          }),
          'utf8',
        ),
        aliceDevKeys.privateKey,
      )
      .toString('base64');

    const act = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        deviceLabel: 'ALICE-WIN-VPS',
        devicePublicKeyPem: aliceDevKeys.publicKeyPem,
        hwidSignalHash: aliceDevKeys.hwidSignalHash,
        osVersion: 'Windows 11 Pro',
        agentVersion: '3.0.0',
        proofTimestampMs: ts,
        proofNonce: nonce,
        proofSignatureEd25519: proofSig,
      });
    expect(act.status).toBe(201);
    aliceDeviceId = act.body.data.deviceId as string;
    aliceDeviceToken = act.body.data.deviceAccessToken as string;
    aliceDeviceRefresh = act.body.data.deviceRefreshToken as string;

    const regMt5 = await request(app)
      .post('/api/v1/mt5/accounts')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        mt5Login: '77112233',
        brokerName: 'Exness',
        brokerServer: 'Exness-MT5Real14',
        accountMode: 'REAL',
      });
    expect(regMt5.status).toBe(201);
    aliceMt5Id = regMt5.body.data.id as string;

    const ownBody = {
      mt5Login: '77112233',
      brokerName: 'Exness',
      brokerServer: 'Exness-MT5Real14',
      accountMode: 'REAL',
      accountCurrency: 'USD',
      balance: 5000,
      equity: 5000,
    };
    const ownSigned = signAgentHeaders({
      privateKey: aliceDevKeys.privateKey,
      deviceId: aliceDeviceId,
      accessToken: aliceDeviceToken,
      hwidSignalHash: aliceDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: ownBody,
    });
    const ownRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(ownSigned.headers)
      .send(ownSigned.rawBodyStr);
    expect(ownRes.status).toBe(200);

    const jobRes = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        mt5AccountId: aliceMt5Id,
        jobType: 'APPLY_CONFIG',
        idempotencyKey: `alice-sec-job-${Date.now()}`,
        payload: { note: 'sync' },
      });
    expect(jobRes.status).toBe(201);
    aliceJobId = jobRes.body.data.jobId as string;

    // Tenant B (Bob)
    const bob = await registerVerifyAndLogin('bob.sec@aurafx.vn', 'VND', 'VN');
    bobId = bob.userId;
    bobJwt = bob.jwt;
    await purchasePaidPlanViaSignedWebhook(bobJwt, 'BASIC_FIX_1M_VND', 'VND', 1250000);

    // Ops ADMIN (both un-MFA and MFA tokens) + SUPER_ADMIN (MFA)
    const ops = await registerVerifyAndLogin('ops.sec@aurafx.vn', 'VND', 'VN');
    opsAdminId = ops.userId;
    await grantRoleInDb(opsAdminId, 'ADMIN');
    const opsLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'ops.sec@aurafx.vn',
      password: 'SecSuite#2026!Strong',
    });
    opsAdminUnmfaJwt = opsLogin.body.data.accessToken as string;
    opsAdminMfaJwt = await enableTotpAndGetMfaJwt(opsAdminUnmfaJwt);

    const sup = await registerVerifyAndLogin('super.sec@aurafx.io', 'USD', 'US');
    superAdminId = sup.userId;
    await grantRoleInDb(superAdminId, 'SUPER_ADMIN');
    const supLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'super.sec@aurafx.io',
      password: 'SecSuite#2026!Strong',
    });
    superAdminMfaJwt = await enableTotpAndGetMfaJwt(supLogin.body.data.accessToken as string);
  }, 60_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. blocks unauthorized access, tampered signatures, and cross-audience JWT confusion (web-api vs mt5-agent)', async () => {
    for (const protectedPath of [
      '/api/v1/users/me',
      '/api/v1/subscriptions/me',
      '/api/v1/payments/history',
      '/api/v1/licenses/me',
      '/api/v1/mt5/accounts',
      '/api/v1/trading/jobs',
      '/api/v1/admin/dashboard/summary',
    ]) {
      const noToken = await request(app).get(protectedPath);
      expect(noToken.status).toBe(401);

      const tampered = await request(app)
        .get(protectedPath)
        .set('Authorization', `Bearer ${aliceJwt.slice(0, -4)}xxxx`);
      expect(tampered.status).toBe(401);

      // Audience confusion: mt5-agent JWT must NEVER authenticate web-api endpoints!
      const agentJwtOnWeb = await request(app)
        .get(protectedPath)
        .set('Authorization', `Bearer ${aliceDeviceToken}`);
      expect(agentJwtOnWeb.status).toBe(401);
    }

    // Audience confusion in reverse: web-api JWT must NEVER authenticate /api/v1/agent/poll!
    const webJwtOnAgent = signAgentHeaders({
      privateKey: aliceDevKeys.privateKey,
      deviceId: aliceDeviceId,
      accessToken: aliceJwt,
      hwidSignalHash: aliceDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const revAttempt = await request(app)
      .post('/api/v1/agent/poll')
      .set(webJwtOnAgent.headers)
      .send(webJwtOnAgent.rawBodyStr);
    expect(revAttempt.status).toBe(401);
  });

  it('02. prevents vertical privilege escalation across USER, un-MFA ADMIN, MFA ADMIN, and SUPER_ADMIN boundaries', async () => {
    // 1. Regular USER denied on all Admin endpoints
    const userOnAdmin = await request(app)
      .get('/api/v1/admin/dashboard/summary')
      .set('Authorization', `Bearer ${aliceJwt}`);
    expect(userOnAdmin.status).toBe(403);

    // 2. Un-MFA ADMIN denied (must complete TOTP step-up MFA)
    const unmfaOnAdmin = await request(app)
      .get('/api/v1/admin/dashboard/summary')
      .set('Authorization', `Bearer ${opsAdminUnmfaJwt}`);
    expect(unmfaOnAdmin.status).toBe(403);
    expect(unmfaOnAdmin.body.error.code).toBe('ADMIN_MFA_REQUIRED');

    // 3. MFA-verified ADMIN cannot escalate roles or publish binary releases (SUPER_ADMIN only)
    const adminGrantRole = await request(app)
      .post(`/api/v1/admin/users/${bobId}/roles`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({ roleCode: 'SUPER_ADMIN', reason: 'Unauthorized self-promotion attempt' });
    expect(adminGrantRole.status).toBe(403);

    const adminPublishRelease = await request(app)
      .post('/api/v1/admin/releases')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        version: '3.9.9',
        channel: 'STABLE',
        downloadUrl: 'https://cdn.aurafx.io/Setup_3.9.9.exe',
        sha256Checksum: 'a'.repeat(64),
        sizeBytes: 10485760,
        justification: 'Ops admin trying to publish binary',
      });
    expect(adminPublishRelease.status).toBe(403);

    // 4. MFA-verified ADMIN cannot suspend a SUPER_ADMIN
    const adminSuspendSuper = await request(app)
      .post(`/api/v1/admin/users/${superAdminId}/suspend`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({ justification: 'Coup attempt against super admin' });
    expect([403, 409]).toContain(adminSuspendSuper.status);

    // 5. ADMIN cannot disable mandatory TOTP 2FA
    const adminDisableTotp = await request(app)
      .post('/api/v1/auth/mfa/totp/disable')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({ currentPassword: 'SecSuite#2026!Strong', totpCode: '123456' });
    expect(adminDisableTotp.status).toBe(403);
  });

  it('03. enforces strict IDOR & PostgreSQL 16 FORCE ROW LEVEL SECURITY cross-tenant isolation between Alice and Bob', async () => {
    // API-level IDOR attempts by Bob against Alice's UUIDs
    const bobReadAliceMt5 = await request(app)
      .get(`/api/v1/mt5/accounts/${aliceMt5Id}`)
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobReadAliceMt5.status).toBe(404);

    const bobPatchAliceMt5 = await request(app)
      .patch(`/api/v1/mt5/accounts/${aliceMt5Id}/config`)
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({ maxLotCap: 0.5 });
    expect(bobPatchAliceMt5.status).toBe(404);

    const bobDeleteAliceMt5 = await request(app)
      .delete(`/api/v1/mt5/accounts/${aliceMt5Id}`)
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobDeleteAliceMt5.status).toBe(404);

    const bobRevokeAliceSession = await request(app)
      .delete(`/api/v1/users/me/sessions/${aliceSessionId}`)
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobRevokeAliceSession.status).toBe(404);

    const bobDeactivateAliceDevice = await request(app)
      .post('/api/v1/licenses/deactivate')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({ deviceId: aliceDeviceId, reason: 'IDOR device hijack attempt' });
    expect(bobDeactivateAliceDevice.status).toBe(404);

    const bobSubmitJobOnAliceMt5 = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        mt5AccountId: aliceMt5Id,
        jobType: 'STOP_AUTO_TRADE',
        idempotencyKey: `idor-job-${Date.now()}`,
      });
    expect(bobSubmitJobOnAliceMt5.status).toBe(404);

    const bobKillSwitchAliceMt5 = await request(app)
      .post('/api/v1/trading/kill-switch')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({ mt5AccountId: aliceMt5Id, action: 'ACTIVATE' });
    expect(bobKillSwitchAliceMt5.status).toBe(404);

    // Database-level FORCE RLS verification: querying inside Bob's tenant context sees ZERO of Alice's rows!
    await withTenantContext(pool, bobId, async ({ client }) => {
      for (const [table, col, targetVal] of [
        ['subscriptions', 'user_id', aliceId],
        ['orders', 'user_id', aliceId],
        ['payment_transactions', 'user_id', aliceId],
        ['licenses', 'user_id', aliceId],
        ['devices', 'id', aliceDeviceId],
        ['mt5_accounts', 'id', aliceMt5Id],
        ['trading_configurations', 'user_id', aliceId],
        ['execution_jobs', 'id', aliceJobId],
        ['user_sessions', 'id', aliceSessionId],
      ] as const) {
        const res = await client.query(
          `SELECT COUNT(*)::int AS cnt FROM public.${table} WHERE ${col} = $1`,
          [targetVal],
        );
        expect(res.rows[0]!.cnt).toBe(0);
      }
    });

    // Direct raw app_login connection without SET LOCAL ROLE app_rw is hard-blocked (42501)
    const rawConn = await pool.connect();
    try {
      await expect(rawConn.query('SELECT * FROM public.users LIMIT 1')).rejects.toMatchObject({
        code: '42501',
      });
    } finally {
      rawConn.release();
    }
  });

  it('04. neutralizes SQL injection and LIKE wildcard payloads without auth bypass or schema harm', async () => {
    const sqliPayloads = [
      "' OR '1'='1' --",
      "admin@aurafx.vn' UNION SELECT NULL,NULL,NULL--",
      "'; DROP TABLE public.users; --",
      '100%_wildcard\\probe',
    ];

    for (const payload of sqliPayloads) {
      const loginAttempt = await request(app).post('/api/v1/auth/login').send({
        email: payload,
        password: "' OR 1=1 --",
      });
      expect([400, 401]).toContain(loginAttempt.status);

      const planAttempt = await request(app).get(
        `/api/v1/plans/${encodeURIComponent(payload)}`,
      );
      expect([400, 404]).toContain(planAttempt.status);

      const adminSearch = await request(app)
        .get(`/api/v1/admin/subscriptions?q=${encodeURIComponent(payload)}`)
        .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
      expect(adminSearch.status).toBe(200);
      expect(Array.isArray(adminSearch.body.data.subscriptions)).toBe(true);
    }

    // Confirm all 41 canonical tables remain intact
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const res = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt
           FROM pg_class c
           JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname <> 'schema_migrations'`,
      );
      expect(res.rows[0]!.cnt).toBe(CANONICAL_41_TABLES.length);
    });
  });

  it('05. enforces security headers (CSP, nosniff, frame-ancestors), CORS origin policy, and blocks open-redirect / unsafe release URLs', async () => {
    const live = await request(app).get('/health/live');
    expect(live.status).toBe(200);
    expect(live.headers['x-powered-by']).toBeUndefined();
    expect(live.headers['x-content-type-options']).toBe('nosniff');
    expect(live.headers['content-security-policy']).toContain("default-src 'none'");
    expect(live.headers['content-security-policy']).toContain("frame-ancestors 'none'");

    // Disallowed CORS origin rejected with 403 CORS_ORIGIN_DENIED
    const evilCors = await request(app)
      .get('/api/v1/plans')
      .set('Origin', 'https://evil-phishing.example');
    expect(evilCors.status).toBe(403);
    expect(evilCors.body.error.code).toBe('CORS_ORIGIN_DENIED');

    // Open-redirect / javascript: URI blocked on checkout successRedirectUrl
    for (const badRedirect of [
      'https://evil-phishing.example/steal-session',
      'javascript:alert(document.cookie)',
    ]) {
      const badChk = await request(app)
        .post('/api/v1/subscriptions/checkout')
        .set('Authorization', `Bearer ${aliceJwt}`)
        .send({
          skuCode: 'PRO_FIX_1M_USD',
          providerCode: 'STRIPE',
          idempotencyKey: `bad-redir-${crypto.randomBytes(6).toString('hex')}`,
          successRedirectUrl: badRedirect,
        });
      expect(badChk.status).toBe(400);
    }

    // Insecure http:// or javascript: release binary URL rejected even for SUPER_ADMIN
    for (const unsafeBinUrl of [
      'http://insecure.aurafx.io/Setup.exe',
      'javascript:alert(1)',
    ]) {
      const badRel = await request(app)
        .post('/api/v1/admin/releases')
        .set('Authorization', `Bearer ${superAdminMfaJwt}`)
        .send({
          version: '3.8.8',
          channel: 'STABLE',
          downloadUrl: unsafeBinUrl,
          sha256Checksum: 'b'.repeat(64),
          sizeBytes: 5000000,
          justification: 'Testing unsafe release URL block',
        });
      expect(badRel.status).toBe(400);
    }
  });

  it('06. enforces double-submit CSRF token and Origin/Referer validation on cookie-authenticated mutations', async () => {
    const login = await request(app).post('/api/v1/auth/login').send({
      email: 'bob.sec@aurafx.vn',
      password: 'SecSuite#2026!Strong',
    });
    expect(login.status).toBe(200);
    const rt = extractCookieValue(login.headers['set-cookie'], REFRESH_COOKIE_NAME);
    const csrf = extractCookieValue(login.headers['set-cookie'], CSRF_COOKIE_NAME);
    expect(rt.length).toBeGreaterThan(20);
    expect(csrf.length).toBeGreaterThan(20);
    const cookieHeader = `${REFRESH_COOKIE_NAME}=${rt}; ${CSRF_COOKIE_NAME}=${csrf}`;

    // 1. Missing X-CSRF-Token -> 403 CSRF_TOKEN_INVALID
    const noCsrf = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Cookie', cookieHeader)
      .set('Origin', 'http://localhost:5173')
      .send({});
    expect(noCsrf.status).toBe(403);
    expect(noCsrf.body.error.code).toBe('CSRF_TOKEN_INVALID');

    // 2. Mismatched X-CSRF-Token -> 403 CSRF_TOKEN_INVALID
    const wrongCsrf = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Cookie', cookieHeader)
      .set('Origin', 'http://localhost:5173')
      .set('X-CSRF-Token', 'forged_csrf_token_value_12345')
      .send({});
    expect(wrongCsrf.status).toBe(403);
    expect(wrongCsrf.body.error.code).toBe('CSRF_TOKEN_INVALID');

    // 3. Cross-origin Referer (without Origin header) -> 403 CSRF_ORIGIN_DENIED
    const evilReferer = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Cookie', cookieHeader)
      .set('Referer', 'https://evil-attacker.example/csrf-form.html')
      .set('X-CSRF-Token', csrf)
      .send({});
    expect(evilReferer.status).toBe(403);
    expect(evilReferer.body.error.code).toBe('CSRF_ORIGIN_DENIED');

    // 4. Valid Origin + matching double-submit X-CSRF-Token -> 200 OK
    const validRefresh = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Cookie', cookieHeader)
      .set('Origin', 'http://localhost:5173')
      .set('X-CSRF-Token', csrf)
      .send({});
    expect(validRefresh.status).toBe(200);
    expect(typeof validRefresh.body.data.accessToken).toBe('string');
  });

  it('07. enforces brute-force account lockout and triggers session/device revocation traps on refresh-token replay (hijack/clone detection)', async () => {
    // A. Brute-force lockout test on dedicated user
    const target = await registerVerifyAndLogin('bruteforce.target@aurafx.io', 'USD', 'US');
    expect(target.userId).toBeTruthy();

    let sawLocked = false;
    for (let i = 0; i < 7; i += 1) {
      globalRateLimiter.resetAll();
      const attempt = await request(app).post('/api/v1/auth/login').send({
        email: 'bruteforce.target@aurafx.io',
        password: `WrongPassword#${i}`,
      });
      if (attempt.status === 423) {
        sawLocked = true;
        expect(attempt.body.error.code).toBe('ACCOUNT_LOCKED');
        break;
      }
      expect(attempt.status).toBe(401);
    }
    expect(sawLocked).toBe(true);

    // Even supplying the RIGHT password while locked must still return 423 ACCOUNT_LOCKED
    globalRateLimiter.resetAll();
    const lockedWithCorrectPw = await request(app).post('/api/v1/auth/login').send({
      email: 'bruteforce.target@aurafx.io',
      password: 'SecSuite#2026!Strong',
    });
    expect(lockedWithCorrectPw.status).toBe(423);

    // B. Web refresh-token replay revokes entire token family
    const desktopLogin = await request(app)
      .post('/api/v1/auth/login')
      .set('X-Client-Platform', 'desktop-agent')
      .send({
        email: 'bob.sec@aurafx.vn',
        password: 'SecSuite#2026!Strong',
      });
    expect(desktopLogin.status).toBe(200);
    const rt1 = desktopLogin.body.data.refreshToken as string;

    const rotate1 = await request(app)
      .post('/api/v1/auth/refresh')
      .set('X-Client-Platform', 'desktop-agent')
      .send({ refreshToken: rt1 });
    expect(rotate1.status).toBe(200);
    const rt2 = rotate1.body.data.refreshToken as string;
    const childAccessJwt = rotate1.body.data.accessToken as string;

    // Attacker replays stolen rt1 -> 401 & revokes entire session family (including rt2 and childAccessJwt!)
    const replayStolenRt1 = await request(app)
      .post('/api/v1/auth/refresh')
      .set('X-Client-Platform', 'desktop-agent')
      .send({ refreshToken: rt1 });
    expect(replayStolenRt1.status).toBe(401);

    const useChildAfterFamilyRevoke = await request(app)
      .get('/api/v1/users/me')
      .set('Authorization', `Bearer ${childAccessJwt}`);
    expect(useChildAfterFamilyRevoke.status).toBe(401);

    const rotate2AfterFamilyRevoke = await request(app)
      .post('/api/v1/auth/refresh')
      .set('X-Client-Platform', 'desktop-agent')
      .send({ refreshToken: rt2 });
    expect(rotate2AfterFamilyRevoke.status).toBe(401);

    // C. Agent Device refresh-token reuse triggers CLONE_SUSPECTED_TOKEN_REUSE
    const devRefreshBody1 = { refreshToken: aliceDeviceRefresh };
    const devRefreshSig1 = signAgentHeaders({
      privateKey: aliceDevKeys.privateKey,
      deviceId: aliceDeviceId,
      hwidSignalHash: aliceDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/token/refresh',
      bodyObj: devRefreshBody1,
    });
    const devRot1 = await request(app)
      .post('/api/v1/agent/token/refresh')
      .set(devRefreshSig1.headers)
      .send(devRefreshSig1.rawBodyStr);
    expect(devRot1.status).toBe(200);
    const rotatedDeviceAccess = devRot1.body.data.deviceAccessToken as string;

    // Cloned machine replays old aliceDeviceRefresh -> revokes device session family!
    const devReplaySig = signAgentHeaders({
      privateKey: aliceDevKeys.privateKey,
      deviceId: aliceDeviceId,
      hwidSignalHash: aliceDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/token/refresh',
      bodyObj: devRefreshBody1,
    });
    const devReplay = await request(app)
      .post('/api/v1/agent/token/refresh')
      .set(devReplaySig.headers)
      .send(devReplaySig.rawBodyStr);
    expect(devReplay.status).toBe(401);

    // Rotated device access token is now immediately dead on /api/v1/agent/poll
    const pollAfterClone = signAgentHeaders({
      privateKey: aliceDevKeys.privateKey,
      deviceId: aliceDeviceId,
      accessToken: rotatedDeviceAccess,
      hwidSignalHash: aliceDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const pollRejected = await request(app)
      .post('/api/v1/agent/poll')
      .set(pollAfterClone.headers)
      .send(pollAfterClone.rawBodyStr);
    expect([401, 403]).toContain(pollRejected.status);
  });

  it('08. blocks MT5 password uploads across all endpoints, scrubs sensitive JSONB audit keys via DB trigger, and suppresses internal error details', async () => {
    for (const forbiddenField of ['password', 'mt5Password', 'investorPassword', 'masterPassword']) {
      const regAttempt = await request(app)
        .post('/api/v1/mt5/accounts')
        .set('Authorization', `Bearer ${aliceJwt}`)
        .send({
          mt5Login: '11223344',
          brokerName: 'Exness',
          brokerServer: 'Exness-MT5Real14',
          accountMode: 'REAL',
          [forbiddenField]: 'MyBrokerTradingSecret123!',
        });
      expect(regAttempt.status).toBe(400);
      expect(regAttempt.body.error.code).toBe('MT5_PASSWORD_UPLOAD_FORBIDDEN');
    }

    const jobWithCred = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        mt5AccountId: aliceMt5Id,
        jobType: 'APPLY_CONFIG',
        idempotencyKey: `cred-leak-job-${Date.now()}`,
        payload: { nested: { mt5_password: 'LeakedBrokerPassword!' } },
      });
    expect(jobWithCred.status).toBe(400);
    expect(jobWithCred.body.error.code).toBe('MT5_PASSWORD_UPLOAD_FORBIDDEN');

    // Verify PostgreSQL JSONB redaction trigger scrubs sensitive keys in audit_logs
    let auditId = '';
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const inserted = await appendAuditLog(client, {
        actorUserId: null,
        actorRole: 'SYSTEM',
        tenantUserId: null,
        action: 'SECURITY_REDACTION_TRIGGER_TEST',
        targetType: 'redaction_probe',
        targetId: 'probe-1',
        requestId: `sec-redact-${uuidv7()}`,
        metadata: {
          safeNote: 'kept',
          password: 'ShouldNeverBeStoredInPlaintext',
          api_secret: 'TopSecretKeyValue',
        },
      });
      auditId = inserted.id;

      const check = await client.query<{ metadata: Record<string, unknown> }>(
        `SELECT metadata FROM public.audit_logs WHERE id = $1`,
        [auditId],
      );
      expect(check.rows[0]!.metadata.safeNote).toBe('kept');
      expect(check.rows[0]!.metadata.password).toBe('[REDACTED_BY_DB_GUARD]');
      expect(check.rows[0]!.metadata.api_secret).toBe('[REDACTED_BY_DB_GUARD]');
    });

    // Verify /users/me and error responses never expose password_hash, totp_secret, or stack traces
    const me = await request(app)
      .get('/api/v1/users/me')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(me.status).toBe(200);
    const serializedProfile = JSON.stringify(me.body);
    expect(serializedProfile).not.toContain('passwordHash');
    expect(serializedProfile).not.toContain('password_hash');
    expect(serializedProfile).not.toContain('$argon2id$');
    expect(serializedProfile).not.toContain('totp_secret');

    const badJson = await request(app)
      .post('/api/v1/auth/login')
      .set('Content-Type', 'application/json')
      .send('{"malformed_json": ');
    expect(badJson.status).toBe(400);
    expect(JSON.stringify(badJson.body)).not.toContain('at Object.');
  });

  it('09. defeats payment webhook spoofing, quarantines amount-tampered webhooks, blocks Agent clock-skew/nonce replay, and enforces IP rate limits despite spoofed headers', async () => {
    // Re-enroll a fresh active device for Alice (since test 07 triggered clone revocation on aliceDeviceId)
    const dev2 = enrollEd25519Keypair();
    const tsNow = Date.now();
    const nNow = crypto.randomBytes(16).toString('hex');
    const sig2 = crypto
      .sign(
        null,
        Buffer.from(
          buildEnrollmentProofMessage({
            userId: aliceId,
            publicKeyFingerprint: dev2.fingerprintSha256,
            hwidSignalHash: dev2.hwidSignalHash,
            proofTimestampMs: tsNow,
            proofNonce: nNow,
          }),
          'utf8',
        ),
        dev2.privateKey,
      )
      .toString('base64');
    const act2 = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        deviceLabel: 'ALICE-REPLAY-TEST-VPS',
        devicePublicKeyPem: dev2.publicKeyPem,
        hwidSignalHash: dev2.hwidSignalHash,
        osVersion: 'Windows 11 Pro',
        agentVersion: '3.0.0',
        proofTimestampMs: tsNow,
        proofNonce: nNow,
        proofSignatureEd25519: sig2,
      });
    expect(act2.status).toBe(201);
    const dev2Id = act2.body.data.deviceId as string;
    const dev2Token = act2.body.data.deviceAccessToken as string;

    // 1. Webhook signature spoofing -> 401
    const chk = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'PRO_FIX_1M_VND',
        providerCode: 'STRIPE',
        idempotencyKey: `sec-wh-tamper-${Date.now()}`,
      });
    expect(chk.status).toBe(201);

    const forgedPayload = JSON.stringify({
      id: `evt_forged_${Date.now()}`,
      type: 'checkout.session.completed',
      data: {
        object: {
          id: chk.body.data.providerCheckoutRef,
          payment_intent: `pi_forged_${Date.now()}`,
          currency: 'VND',
          amount_total: 2500000,
          metadata: { orderNumber: chk.body.data.orderNumber },
        },
      },
    });
    const forgedAttempt = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set('Stripe-Signature', `t=${Math.floor(Date.now() / 1000)},v1=${'deadbeef'.repeat(8)}`)
      .send(forgedPayload);
    expect(forgedAttempt.status).toBe(401);

    // 2. Signed webhook with tampered underpaid amount -> QUARANTINED_MISMATCH (does NOT activate PRO!)
    const underpaidBody = JSON.stringify({
      id: `evt_underpaid_${Date.now()}`,
      type: 'checkout.session.completed',
      data: {
        object: {
          id: chk.body.data.providerCheckoutRef,
          payment_intent: `pi_underpaid_${Date.now()}`,
          currency: 'VND',
          amount_total: 1000, // 1,000 VND instead of 2,500,000 VND!
          metadata: { orderNumber: chk.body.data.orderNumber },
        },
      },
    });
    const underpaidSig = buildSignedTimestampedHmacHeader(
      underpaidBody,
      process.env.STRIPE_WEBHOOK_SECRET!,
    );
    const underpaidRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set('Stripe-Signature', underpaidSig)
      .send(underpaidBody);
    expect([200, 202, 409, 422]).toContain(underpaidRes.status);

    const bobSubCheck = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobSubCheck.status).toBe(200);
    expect(bobSubCheck.body.data.subscription.plan_code).toBe('BASIC');

    const whList = await request(app)
      .get('/api/v1/admin/webhooks?processingStatus=QUARANTINED_MISMATCH')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(whList.status).toBe(200);
    expect(whList.body.data.webhooks.length).toBeGreaterThanOrEqual(1);

    // 3. Agent clock-skew outside ±60s -> 401
    const stalePoll = signAgentHeaders({
      privateKey: dev2.privateKey,
      deviceId: dev2Id,
      accessToken: dev2Token,
      hwidSignalHash: dev2.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
      timestampMsOverride: Date.now() - 10 * 60_000,
    });
    const staleRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(stalePoll.headers)
      .send(stalePoll.rawBodyStr);
    expect(staleRes.status).toBe(401);

    // 4. Agent exact single-use nonce replay within valid window -> blocked!
    const validPoll = signAgentHeaders({
      privateKey: dev2.privateKey,
      deviceId: dev2Id,
      accessToken: dev2Token,
      hwidSignalHash: dev2.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const firstPoll = await request(app)
      .post('/api/v1/agent/poll')
      .set(validPoll.headers)
      .send(validPoll.rawBodyStr);
    expect(firstPoll.status).toBe(200);

    const replayedPoll = await request(app)
      .post('/api/v1/agent/poll')
      .set(validPoll.headers)
      .send(validPoll.rawBodyStr);
    expect([401, 409]).toContain(replayedPoll.status);

    // 5. Spoofed X-Forwarded-For (with trustProxy: false) cannot bypass IP rate limit on /auth/resend-verification (max 5 / 15m)
    globalRateLimiter.resetAll();
    let rateLimited = false;
    for (let i = 0; i < 8; i += 1) {
      const r = await request(app)
        .post('/api/v1/auth/resend-verification')
        .set('X-Forwarded-For', `203.0.113.${i + 10}`)
        .send({ email: 'nonexistent.ratelimit@aurafx.io' });
      if (r.status === 429) {
        rateLimited = true;
        break;
      }
    }
    expect(rateLimited).toBe(true);

    // Audit hash chain remains 100% intact after all adversarial security probes
    const chain = await verifyAuditHashChain(pool);
    expect(chain.valid).toBe(true);
  });
});
