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
import { verifyAuditHashChain } from '../src/db/audit.ts';
import { createAppDatabasePool, withPrivilegedContext } from '../src/db/client.ts';
import { rollbackAllMigrationsForTest, runMigrations } from '../src/db/migrate.ts';
import { uuidv7 } from '../src/db/schema/utils.ts';
import { seedDatabase } from '../src/db/seed.ts';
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
  accessToken: string;
  hwidSignalHash: string;
  method: string;
  pathWithQuery: string;
  bodyObj?: Record<string, unknown>;
}) {
  const rawBodyStr = JSON.stringify(params.bodyObj ?? {});
  const tsMs = Date.now();
  const nonce = crypto.randomBytes(16).toString('hex');
  const canonical = buildAgentRequestCanonicalString({
    method: params.method,
    pathWithQuery: params.pathWithQuery,
    deviceId: params.deviceId,
    timestampMs: tsMs,
    nonce,
    rawBody: rawBodyStr,
  });
  const sig = crypto.sign(null, Buffer.from(canonical, 'utf8'), params.privateKey).toString('base64');
  return {
    rawBodyStr,
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${params.accessToken}`,
      'X-Device-Id': params.deviceId,
      'X-Timestamp': String(tsMs),
      'X-Nonce': nonce,
      'X-Agent-Version': '3.0.0',
      'X-Signature-Ed25519': sig,
      'X-Hwid-Signal': params.hwidSignalHash,
    },
  };
}

describe('TASK 11 — Phase 8 Admin Dashboard, Global Trading Safety & Release Endpoints', () => {
  let pool: pg.Pool;
  let app: Express;

  let vndUserId = '';
  let vndUserJwt = '';
  let usdUserId = '';
  let usdUserJwt = '';

  let opsAdminId = '';
  let opsAdminUnmfaJwt = '';
  let opsAdminMfaJwt = '';

  let superAdminId = '';
  let superAdminMfaJwt = '';

  async function registerVerifyAndLogin(
    email: string,
    currency: 'VND' | 'USD',
    countryCode: string,
  ): Promise<{ userId: string; jwt: string }> {
    clearCapturedOutboxForTest();
    const reg = await request(app)
      .post('/api/v1/auth/register')
      .send({
        email,
        password: 'AdminSuite#2026!Pass',
        fullName: email.split('@')[0],
        countryCode,
        preferredCurrency: currency,
        acceptRiskDisclosure: true,
      });
    expect(reg.status).toBe(201);
    const userId = reg.body.data.userId as string;

    const token = getCapturedOutboxForTest(email, 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    expect(token.length).toBeGreaterThan(20);

    const ver = await request(app).post('/api/v1/auth/verify-email').send({ token });
    expect(ver.status).toBe(200);

    const login = await request(app).post('/api/v1/auth/login').send({
      email,
      password: 'AdminSuite#2026!Pass',
    });
    expect(login.status).toBe(200);
    return { userId, jwt: login.body.data.accessToken as string };
  }

  async function grantRoleInDb(targetUserId: string, roleCode: 'ADMIN' | 'SUPER_ADMIN') {
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const roleRes = await client.query<{ id: string }>(
        `SELECT id FROM public.roles WHERE code = $1`,
        [roleCode],
      );
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
         VALUES ($1, $2, $3, 'Test bootstrap')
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
    const secretBase32 = setup.body.data.secretBase32 as string;
    const code = computeTotpCode(secretBase32);

    const enable = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${jwt}`)
      .send({ totpCode: code });
    expect(enable.status).toBe(200);
    return enable.body.data.accessToken as string;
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

    app = createApp({ pool });

    const vndUser = await registerVerifyAndLogin('vnd.customer@aurafx.vn', 'VND', 'VN');
    vndUserId = vndUser.userId;
    vndUserJwt = vndUser.jwt;

    const usdUser = await registerVerifyAndLogin('usd.customer@aurafx.io', 'USD', 'US');
    usdUserId = usdUser.userId;
    usdUserJwt = usdUser.jwt;

    const opsAdmin = await registerVerifyAndLogin('ops.admin@aurafx.vn', 'VND', 'VN');
    opsAdminId = opsAdmin.userId;
    await grantRoleInDb(opsAdminId, 'ADMIN');
    // Re-login after role grant so JWT carries ADMIN role (still mfaVerified: false)
    const opsLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'ops.admin@aurafx.vn',
      password: 'AdminSuite#2026!Pass',
    });
    opsAdminUnmfaJwt = opsLogin.body.data.accessToken as string;

    const superAdm = await registerVerifyAndLogin('super.admin@aurafx.vn', 'USD', 'US');
    superAdminId = superAdm.userId;
    await grantRoleInDb(superAdminId, 'SUPER_ADMIN');
    const supLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'super.admin@aurafx.vn',
      password: 'AdminSuite#2026!Pass',
    });
    superAdminMfaJwt = await enableTotpAndGetMfaJwt(supLogin.body.data.accessToken as string);

    // Complete 1 VND payment & 1 USD payment via signed STRIPE webhook for multi-currency MRR verification
    for (const item of [
      { jwt: vndUserJwt, sku: 'BASIC_FIX_1M_VND', currency: 'VND', amountMinor: 1250000 },
      { jwt: usdUserJwt, sku: 'PRO_REC_1M_USD', currency: 'USD', amountMinor: 10000, rec: true },
    ] as const) {
      const chk = await request(app)
        .post('/api/v1/subscriptions/checkout')
        .set('Authorization', `Bearer ${item.jwt}`)
        .send({
          skuCode: item.sku,
          providerCode: 'STRIPE',
          idempotencyKey: `chk-${item.sku}-${Date.now()}`,
          recurringConsent: 'rec' in item ? item.rec : false,
        });
      expect(chk.status).toBe(201);

      const whBody = JSON.stringify({
        id: `evt_${crypto.randomBytes(8).toString('hex')}`,
        type: 'checkout.session.completed',
        data: {
          object: {
            id: chk.body.data.providerCheckoutRef,
            payment_intent: `pi_${crypto.randomBytes(8).toString('hex')}`,
            currency: item.currency,
            amount_total: item.amountMinor,
            ...('rec' in item && item.rec
              ? { subscription: `sub_rec_${crypto.randomBytes(6).toString('hex')}` }
              : {}),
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
  }, 60_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. exposes public release metadata with Ed25519 lease public key and serves installer binary safely', async () => {
    const latest = await request(app).get('/api/v1/releases/latest');
    expect(latest.status).toBe(200);
    expect(latest.body.data.fileName).toBe('Setup_Apex_Sniper_VIP.exe');
    expect(latest.body.data.leaseEd25519PublicKeyPem).toContain('BEGIN PUBLIC KEY');

    if (latest.body.data.localBinaryAvailable) {
      expect(latest.body.data.sha256Checksum).toMatch(/^[0-9a-f]{64}$/);
      const dl = await request(app).get('/api/v1/releases/download-installer');
      expect(dl.status).toBe(200);
      expect(dl.headers['x-content-sha256']).toBe(latest.body.data.sha256Checksum);
    }
  });

  it('02. strictly blocks regular USER and un-MFA ADMIN from all Phase 8 Admin endpoints', async () => {
    for (const ep of [
      '/api/v1/admin/dashboard/summary',
      `/api/v1/admin/users/${vndUserId}`,
      '/api/v1/admin/subscriptions',
      '/api/v1/admin/payments',
      '/api/v1/admin/webhooks',
      '/api/v1/admin/licenses',
      '/api/v1/admin/system/health',
      '/api/v1/admin/audit-logs',
    ]) {
      const userAttempt = await request(app)
        .get(ep)
        .set('Authorization', `Bearer ${vndUserJwt}`);
      expect(userAttempt.status).toBe(403);

      const unmfaAdminAttempt = await request(app)
        .get(ep)
        .set('Authorization', `Bearer ${opsAdminUnmfaJwt}`);
      expect(unmfaAdminAttempt.status).toBe(403);
      expect(unmfaAdminAttempt.body.error.code).toBe('ADMIN_MFA_REQUIRED');
    }

    // Enable TOTP MFA for opsAdmin
    opsAdminMfaJwt = await enableTotpAndGetMfaJwt(opsAdminUnmfaJwt);
  });

  it('03. returns currency-isolated VND & USD MRR/revenue KPIs and healthy SHA-256 audit status', async () => {
    const sum = await request(app)
      .get('/api/v1/admin/dashboard/summary')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(sum.status).toBe(200);

    const d = sum.body.data;
    expect(d.users.total).toBeGreaterThanOrEqual(4);
    expect(d.subscriptions.active).toBe(2);
    expect(d.mrrMinorByCurrency.VND).toBe(1250000);
    expect(d.mrrMinorByCurrency.USD).toBe(10000);
    expect(d.revenue30dMinorByCurrency.VND).toBe(1250000);
    expect(d.revenue30dMinorByCurrency.USD).toBe(10000);
    expect(d.payments.succeeded).toBe(2);
    expect(d.systemHealth.auditChainValid).toBe(true);

    const health = await request(app)
      .get('/api/v1/admin/system/health')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(health.status).toBe(200);
    expect(health.body.data.database.connected).toBe(true);
    expect(health.body.data.auditChain.valid).toBe(true);
  });

  it('04. inspects tenant detail without leaking credentials and cascades user suspend/reactivate into entitlements & license', async () => {
    const detailBefore = await request(app)
      .get(`/api/v1/admin/users/${vndUserId}`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(detailBefore.status).toBe(200);
    const serialized = JSON.stringify(detailBefore.body.data);
    expect(serialized).not.toContain('password_hash');
    expect(serialized).not.toContain('totp_secret');
    expect(detailBefore.body.data.currentEntitlements.effective_status).toBe('ACTIVE_PAID');
    expect(detailBefore.body.data.licenses[0].status).toBe('ACTIVE');

    const susp = await request(app)
      .post(`/api/v1/admin/users/${vndUserId}/suspend`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({ justification: 'Compliance review hold test' });
    expect(susp.status).toBe(200);

    const detailSuspended = await request(app)
      .get(`/api/v1/admin/users/${vndUserId}`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(detailSuspended.body.data.currentEntitlements.effective_status).toBe('SUSPENDED');
    expect(detailSuspended.body.data.currentEntitlements.can_execute_new_trades).toBe(false);
    expect(detailSuspended.body.data.licenses[0].status).toBe('SUSPENDED');

    const react = await request(app)
      .post(`/api/v1/admin/users/${vndUserId}/reactivate`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({ justification: 'Compliance review cleared' });
    expect(react.status).toBe(200);

    // Suspension revoked prior sessions; re-login after reactivation to obtain a fresh web JWT
    const reloginVnd = await request(app).post('/api/v1/auth/login').send({
      email: 'vnd.customer@aurafx.vn',
      password: 'AdminSuite#2026!Pass',
    });
    expect(reloginVnd.status).toBe(200);
    vndUserJwt = reloginVnd.body.data.accessToken as string;

    const detailRestored = await request(app)
      .get(`/api/v1/admin/users/${vndUserId}`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(detailRestored.body.data.currentEntitlements.effective_status).toBe('ACTIVE_PAID');
    expect(detailRestored.body.data.currentEntitlements.can_execute_new_trades).toBe(true);
    expect(detailRestored.body.data.licenses[0].status).toBe('ACTIVE');
  });

  it('05. supports audited subscription adjustments, license revoke/re-issue, and payment/webhook inspection', async () => {
    const subs = await request(app)
      .get('/api/v1/admin/subscriptions?q=vnd.customer')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(subs.status).toBe(200);
    expect(subs.body.data.subscriptions.length).toBe(1);
    const subId = subs.body.data.subscriptions[0].id as string;

    const adjPlan = await request(app)
      .post(`/api/v1/admin/subscriptions/${subId}/adjust`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        action: 'CHANGE_PLAN',
        planCode: 'PRO',
        justification: 'Support upgrade to PRO tier',
      });
    expect(adjPlan.status).toBe(200);
    expect(adjPlan.body.data.planCode).toBe('PRO');

    // Verify CHANGE_PLAN re-pointed plan_price_id so VND MRR reflects PRO_FIX_1M_VND (2,500,000)
    const sumAfterPlanChange = await request(app)
      .get('/api/v1/admin/dashboard/summary')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(sumAfterPlanChange.body.data.mrrMinorByCurrency.VND).toBe(2500000);

    const adjExt = await request(app)
      .post(`/api/v1/admin/subscriptions/${subId}/adjust`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        action: 'EXTEND_EXPIRY',
        extendDays: 10,
        justification: 'SLA downtime compensation +10 days',
      });
    expect(adjExt.status).toBe(200);

    // Payments & Webhooks inspection
    const payments = await request(app)
      .get('/api/v1/admin/payments')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(payments.status).toBe(200);
    expect(payments.body.data.payments.length).toBe(2);

    const webhooks = await request(app)
      .get('/api/v1/admin/webhooks')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(webhooks.status).toBe(200);
    expect(webhooks.body.data.webhooks.length).toBeGreaterThanOrEqual(2);

    // Enroll an Ed25519 device for vndUser -> revoke license -> unrevoke/re-issue -> verify same device can re-activate cleanly!
    const vndDev = enrollEd25519Keypair();
    const enrollTs1 = Date.now();
    const enrollNonce1 = crypto.randomBytes(16).toString('hex');
    const enrollSig1 = crypto
      .sign(
        null,
        Buffer.from(
          buildEnrollmentProofMessage({
            userId: vndUserId,
            publicKeyFingerprint: vndDev.fingerprintSha256,
            hwidSignalHash: vndDev.hwidSignalHash,
            proofTimestampMs: enrollTs1,
            proofNonce: enrollNonce1,
          }),
          'utf8',
        ),
        vndDev.privateKey,
      )
      .toString('base64');

    const act1 = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${vndUserJwt}`)
      .send({
        deviceLabel: 'VN-VPS-01',
        devicePublicKeyPem: vndDev.publicKeyPem,
        hwidSignalHash: vndDev.hwidSignalHash,
        osVersion: 'Windows 11 Pro 23H2',
        agentVersion: '3.0.0',
        proofTimestampMs: enrollTs1,
        proofNonce: enrollNonce1,
        proofSignatureEd25519: enrollSig1,
      });
    expect(act1.status).toBe(201);

    const lics = await request(app)
      .get('/api/v1/admin/licenses?q=vnd.customer')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(lics.status).toBe(200);
    const licId = lics.body.data.licenses[0].id as string;

    const rev = await request(app)
      .post(`/api/v1/admin/licenses/${licId}/revoke`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        reason: 'Compromised VPS key rotation',
        justification: 'Customer reported old VPS decommissioned',
      });
    expect(rev.status).toBe(200);

    const reissue = await request(app)
      .post('/api/v1/admin/licenses/issue')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        targetUserId: vndUserId,
        unrevokeIfRevoked: true,
        justification: 'Re-enabled primary license after VPS rotation',
      });
    expect(reissue.status).toBe(200);
    expect(reissue.body.data.license.status).toBe('ACTIVE');

    // Re-activating the previously revoked device now succeeds 201 (MED-T11-02)
    const enrollTs2 = Date.now();
    const enrollNonce2 = crypto.randomBytes(16).toString('hex');
    const enrollSig2 = crypto
      .sign(
        null,
        Buffer.from(
          buildEnrollmentProofMessage({
            userId: vndUserId,
            publicKeyFingerprint: vndDev.fingerprintSha256,
            hwidSignalHash: vndDev.hwidSignalHash,
            proofTimestampMs: enrollTs2,
            proofNonce: enrollNonce2,
          }),
          'utf8',
        ),
        vndDev.privateKey,
      )
      .toString('base64');
    const act2 = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${vndUserJwt}`)
      .send({
        deviceLabel: 'VN-VPS-01',
        devicePublicKeyPem: vndDev.publicKeyPem,
        hwidSignalHash: vndDev.hwidSignalHash,
        osVersion: 'Windows 11 Pro 23H2',
        agentVersion: '3.0.0',
        proofTimestampMs: enrollTs2,
        proofNonce: enrollNonce2,
        proofSignatureEd25519: enrollSig2,
      });
    expect(act2.status).toBe(201);
  });

  it('06. propagates Global Trading Safety freeze/ceilings & user suspension to live Agents/jobs and hardens HTTPS release publishing', async () => {
    // Enroll a live Windows Agent for usdUser & verify ownership of MT5 #99887766
    const usdDev = enrollEd25519Keypair();
    const ts = Date.now();
    const nonce = crypto.randomBytes(16).toString('hex');
    const sig = crypto
      .sign(
        null,
        Buffer.from(
          buildEnrollmentProofMessage({
            userId: usdUserId,
            publicKeyFingerprint: usdDev.fingerprintSha256,
            hwidSignalHash: usdDev.hwidSignalHash,
            proofTimestampMs: ts,
            proofNonce: nonce,
          }),
          'utf8',
        ),
        usdDev.privateKey,
      )
      .toString('base64');

    const actUsd = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${usdUserJwt}`)
      .send({
        deviceLabel: 'US-NY-VPS-01',
        devicePublicKeyPem: usdDev.publicKeyPem,
        hwidSignalHash: usdDev.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: ts,
        proofNonce: nonce,
        proofSignatureEd25519: sig,
      });
    expect(actUsd.status).toBe(201);
    const usdDeviceId = actUsd.body.data.deviceId as string;
    const usdDeviceToken = actUsd.body.data.deviceAccessToken as string;

    const regMt5 = await request(app)
      .post('/api/v1/mt5/accounts')
      .set('Authorization', `Bearer ${usdUserJwt}`)
      .send({
        mt5Login: '99887766',
        brokerName: 'Exness',
        brokerServer: 'Exness-MT5Real14',
        accountMode: 'REAL',
      });
    expect(regMt5.status).toBe(201);
    const mt5Id = regMt5.body.data.id as string;

    // Agent proves live terminal ownership -> status ACTIVE, connection_state ONLINE
    const ownBody = {
      mt5Login: '99887766',
      brokerName: 'Exness',
      brokerServer: 'Exness-MT5Real14',
      accountMode: 'REAL',
      accountCurrency: 'USD',
      balance: 10000,
      equity: 10000,
    };
    const ownSigned = signAgentHeaders({
      privateKey: usdDev.privateKey,
      deviceId: usdDeviceId,
      accessToken: usdDeviceToken,
      hwidSignalHash: usdDev.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: ownBody,
    });
    const ownRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(ownSigned.headers)
      .send(ownSigned.rawBodyStr);
    expect(ownRes.status).toBe(200);

    // Dashboard summary now accurately counts activeConnectedAccounts = 1 (connection_state = 'ONLINE')
    const sumOnline = await request(app)
      .get('/api/v1/admin/dashboard/summary')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(sumOnline.body.data.mt5.activeConnectedAccounts).toBe(1);

    // Customer configures maxLotCap = 4.0 while global ceiling is still 50.0
    const initialLotCfg = await request(app)
      .patch(`/api/v1/mt5/accounts/${mt5Id}/config`)
      .set('Authorization', `Bearer ${usdUserJwt}`)
      .send({ maxLotCap: 4.0, maxDailyDdPct: 5.0, maxTotalDdPct: 10.0 });
    expect(initialLotCfg.status).toBe(200);

    // Reject inverted drawdown ordering (maxDailyDdPct > existing maxTotalDdPct)
    const badDdOrder = await request(app)
      .patch(`/api/v1/mt5/accounts/${mt5Id}/config`)
      .set('Authorization', `Bearer ${usdUserJwt}`)
      .send({ maxDailyDdPct: 15.0 });
    expect(badDdOrder.status).toBe(400);
    expect(badDdOrder.body.error.code).toBe('INVALID_DRAWDOWN_ORDER');

    // Admin tightens global safety lot ceiling to 2.50 AND activates Platform-Wide Emergency Freeze (globalTradingEnabled: false)
    const freezeSafety = await request(app)
      .put('/api/v1/admin/system/safety-limits')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        globalTradingEnabled: false,
        maxLotCapCeiling: 2.5,
        maxOpenPositionsCeiling: 10,
        justification: 'Emergency NFP flash-crash platform freeze & 2.50 lot cap',
      });
    expect(freezeSafety.status).toBe(200);

    // Running Agent polling /api/v1/agent/poll immediately receives signed lease with canExecuteNewTrades=false & clamped max_lot_cap='2.50'!
    const pollFrozenSigned = signAgentHeaders({
      privateKey: usdDev.privateKey,
      deviceId: usdDeviceId,
      accessToken: usdDeviceToken,
      hwidSignalHash: usdDev.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const pollFrozen = await request(app)
      .post('/api/v1/agent/poll')
      .set(pollFrozenSigned.headers)
      .send(pollFrozenSigned.rawBodyStr);
    expect(pollFrozen.status).toBe(200);
    expect(pollFrozen.body.data.signedEntitlementLease.payload.canExecuteNewTrades).toBe(false);
    expect(pollFrozen.body.data.signedEntitlementLease.payload.effectiveStatus).toBe(
      'GLOBAL_SAFETY_HALTED',
    );
    expect(pollFrozen.body.data.accounts[0].auto_trade_enabled).toBe(false);
    expect(pollFrozen.body.data.accounts[0].max_lot_cap).toBe('2.50');

    // Re-enable globalTradingEnabled: true (keeping maxLotCapCeiling: 2.5) -> signed lease clamps PRO maxLotSize to '2.50'
    await request(app)
      .put('/api/v1/admin/system/safety-limits')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({
        globalTradingEnabled: true,
        maxLotCapCeiling: 2.5,
        justification: 'Unfreeze trading while maintaining 2.50 lot ceiling',
      });

    const pollClampedSigned = signAgentHeaders({
      privateKey: usdDev.privateKey,
      deviceId: usdDeviceId,
      accessToken: usdDeviceToken,
      hwidSignalHash: usdDev.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const pollClamped = await request(app)
      .post('/api/v1/agent/poll')
      .set(pollClampedSigned.headers)
      .send(pollClampedSigned.rawBodyStr);
    expect(pollClamped.status).toBe(200);
    expect(pollClamped.body.data.signedEntitlementLease.payload.canExecuteNewTrades).toBe(true);
    expect(pollClamped.body.data.signedEntitlementLease.payload.maxLotSize).toBe('2.50');

    // Queue a START_AUTO_TRADE job, then suspend usdUser -> verify queued job is CANCELLED and connection_state='OFFLINE'
    const startJob = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${usdUserJwt}`)
      .send({
        mt5AccountId: mt5Id,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: `job-before-suspend-${Date.now()}`,
      });
    expect(startJob.status).toBe(201);
    const queuedJobId = startJob.body.data.jobId as string;

    const suspUsd = await request(app)
      .post(`/api/v1/admin/users/${usdUserId}/suspend`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send({ justification: 'Risk review suspension cascade test' });
    expect(suspUsd.status).toBe(200);

    const usdDetailSusp = await request(app)
      .get(`/api/v1/admin/users/${usdUserId}`)
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(usdDetailSusp.body.data.mt5Accounts[0].connection_state).toBe('OFFLINE');
    expect(usdDetailSusp.body.data.mt5Accounts[0].auto_trade_enabled).toBe(false);

    const cancelledCheck = await withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
      client.query<{ status: string }>(
        `SELECT status FROM public.execution_jobs WHERE id = $1`,
        [queuedJobId],
      ),
    );
    expect(cancelledCheck.rows[0]?.status).toBe('CANCELLED');

    // Release publishing hardening: reject javascript: & http:// (400), reject ADMIN (403), accept SUPER_ADMIN https:// (201), reject duplicate SemVer (409), and 302 redirect on /download-installer
    for (const badUrl of [
      'javascript:alert(1)',
      'http://insecure.aurafx.io/Setup_Apex_Sniper_VIP.exe',
    ]) {
      const badRel = await request(app)
        .post('/api/v1/admin/releases')
        .set('Authorization', `Bearer ${superAdminMfaJwt}`)
        .send({
          version: '3.0.9',
          downloadUrl: badUrl,
          sha256Checksum: 'b'.repeat(64),
          sizeBytes: 1700000,
          ed25519Signature: Buffer.alloc(64, 5).toString('base64'),
          releaseNotes: 'Invalid scheme test',
          justification: 'Testing scheme validation',
        });
      expect(badRel.status).toBe(400);
    }

    const releasePayload = {
      version: '3.1.0',
      minProtocolVersion: 1,
      downloadUrl: 'https://releases.aurafx.io/Setup_Apex_Sniper_VIP_3.1.0.exe',
      sha256Checksum: 'a'.repeat(64),
      sizeBytes: 1750000,
      ed25519Signature: Buffer.alloc(64, 7).toString('base64'),
      releaseNotes: 'Signed Agent v3.1.0 security update',
      isMandatory: false,
      justification: 'Signed production release v3.1.0',
    };

    const opsPub = await request(app)
      .post('/api/v1/admin/releases')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`)
      .send(releasePayload);
    expect(opsPub.status).toBe(403);

    const supPub = await request(app)
      .post('/api/v1/admin/releases')
      .set('Authorization', `Bearer ${superAdminMfaJwt}`)
      .send(releasePayload);
    expect(supPub.status).toBe(201);

    const dupPub = await request(app)
      .post('/api/v1/admin/releases')
      .set('Authorization', `Bearer ${superAdminMfaJwt}`)
      .send(releasePayload);
    expect(dupPub.status).toBe(409);
    expect(dupPub.body.error.code).toBe('RELEASE_VERSION_ALREADY_EXISTS');

    const latestAfter = await request(app).get('/api/v1/releases/latest');
    expect(latestAfter.status).toBe(200);
    expect(latestAfter.body.data.version).toBe('3.1.0');

    const dlRedirect = await request(app).get('/api/v1/releases/download-installer');
    expect(dlRedirect.status).toBe(302);
    expect(dlRedirect.headers.location).toBe(
      'https://releases.aurafx.io/Setup_Apex_Sniper_VIP_3.1.0.exe',
    );

    const logs = await request(app)
      .get('/api/v1/admin/audit-logs?limit=25')
      .set('Authorization', `Bearer ${opsAdminMfaJwt}`);
    expect(logs.status).toBe(200);
    expect(logs.body.data.chainVerification.valid).toBe(true);
    expect(logs.body.data.entries.length).toBeGreaterThan(0);

    const chain = await verifyAuditHashChain(pool);
    expect(chain.valid).toBe(true);
  });
});
