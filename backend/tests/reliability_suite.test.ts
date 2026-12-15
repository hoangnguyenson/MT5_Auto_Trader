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
import {
  createAppDatabasePool,
  withPrivilegedContext,
  withTenantContext,
} from '../src/db/client.ts';
import { rollbackAllMigrationsForTest, runMigrations } from '../src/db/migrate.ts';
import { seedDatabase } from '../src/db/seed.ts';
import { buildAgentRequestCanonicalString } from '../src/modules/agent_gateway/agent_gateway.service.ts';
import { BillingService } from '../src/modules/billing/billing.service.ts';
import { buildEnrollmentProofMessage } from '../src/modules/licensing/licensing.service.ts';
import { buildSignedTimestampedHmacHeader } from '../src/modules/payments/adapters.ts';
import { TradingJobService } from '../src/modules/trading/trading.service.ts';
import { sha256Hex } from '../src/security/crypto.ts';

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

describe('TASK 13 — Phase 10 Reliability, Fault-Tolerance & Uncertain Order Reconciliation Suite', () => {
  let pool: pg.Pool;
  let app: Express;

  let referrerId = '';
  let referrerJwt = '';
  let referrerCode = '';

  let traderId = '';
  let traderJwt = '';
  let traderDeviceId = '';
  let traderDeviceToken = '';
  const traderDevKeys = enrollEd25519Keypair();
  let traderMt5Id = '';

  async function registerVerifyAndLogin(
    email: string,
    currency: 'VND' | 'USD',
    countryCode: string,
    referralCode?: string,
  ) {
    clearCapturedOutboxForTest();
    const reg = await request(app)
      .post('/api/v1/auth/register')
      .send({
        email,
        password: 'RelSuite#2026!Strong',
        fullName: email.split('@')[0],
        countryCode,
        preferredCurrency: currency,
        acceptRiskDisclosure: true,
        ...(referralCode ? { referralCode } : {}),
      });
    expect(reg.status).toBe(201);
    const userId = reg.body.data.userId as string;
    const token = getCapturedOutboxForTest(email, 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    const ver = await request(app).post('/api/v1/auth/verify-email').send({ token });
    expect(ver.status).toBe(200);

    const login = await request(app).post('/api/v1/auth/login').send({
      email,
      password: 'RelSuite#2026!Strong',
    });
    expect(login.status).toBe(200);
    return { userId, jwt: login.body.data.accessToken as string };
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

    const refUser = await registerVerifyAndLogin('referrer.rel@aurafx.io', 'USD', 'US');
    referrerId = refUser.userId;
    referrerJwt = refUser.jwt;

    const affMe = await request(app)
      .get('/api/v1/affiliate/me')
      .set('Authorization', `Bearer ${referrerJwt}`);
    expect(affMe.status).toBe(200);
    referrerCode = affMe.body.data.referralCode as string;
    expect(referrerCode.length).toBeGreaterThanOrEqual(6);

    const trUser = await registerVerifyAndLogin(
      'trader.rel@aurafx.io',
      'USD',
      'US',
      referrerCode,
    );
    traderId = trUser.userId;
    traderJwt = trUser.jwt;
  }, 60_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. handles 5 concurrent duplicate payment webhooks idempotently (single subscription, single payment, single 15% affiliate credit)', async () => {
    const chk = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        skuCode: 'PRO_FIX_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: `rel-dup-wh-${Date.now()}`,
        recurringConsent: false,
      });
    expect(chk.status).toBe(201);

    const sharedEventId = `evt_rel_concurrent_${crypto.randomBytes(8).toString('hex')}`;
    const sharedPi = `pi_rel_concurrent_${crypto.randomBytes(8).toString('hex')}`;
    const whBody = JSON.stringify({
      id: sharedEventId,
      type: 'checkout.session.completed',
      data: {
        object: {
          id: chk.body.data.providerCheckoutRef,
          payment_intent: sharedPi,
          currency: 'USD',
          amount_total: 10000,
          metadata: { orderNumber: chk.body.data.orderNumber },
        },
      },
    });
    const sig = buildSignedTimestampedHmacHeader(whBody, process.env.STRIPE_WEBHOOK_SECRET!);

    // Fire 5 duplicate webhooks simultaneously
    const responses = await Promise.all(
      Array.from({ length: 5 }, () =>
        request(app)
          .post('/api/v1/payments/webhook/stripe')
          .set('Content-Type', 'application/json')
          .set('Stripe-Signature', sig)
          .send(whBody),
      ),
    );
    for (const r of responses) {
      expect(r.status).toBe(200);
    }

    // Verify exact single records in PostgreSQL (zero double-activation or double-crediting!)
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const subCnt = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt FROM public.subscriptions WHERE user_id = $1 AND status = 'ACTIVE'`,
        [traderId],
      );
      expect(subCnt.rows[0]!.cnt).toBe(1);

      const txCnt = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt FROM public.payment_transactions WHERE user_id = $1 AND status = 'SUCCEEDED'`,
        [traderId],
      );
      expect(txCnt.rows[0]!.cnt).toBe(1);

      const invCnt = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt FROM public.invoices WHERE user_id = $1`,
        [traderId],
      );
      expect(invCnt.rows[0]!.cnt).toBe(1);

      const affCnt = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt FROM public.affiliate_credit_events WHERE user_id = $1 AND event_type = 'EARNED'`,
        [referrerId],
      );
      expect(affCnt.rows[0]!.cnt).toBe(1);
    });
  });

  it('02. transitions timed-out EXECUTING jobs to UNKNOWN without auto-retrying, enforces CAS /start fence, and reconciles cleanly after Agent recovery', async () => {
    // Enroll Trader's device & verify MT5 ownership
    const ts = Date.now();
    const nonce = crypto.randomBytes(16).toString('hex');
    const proofSig = crypto
      .sign(
        null,
        Buffer.from(
          buildEnrollmentProofMessage({
            userId: traderId,
            publicKeyFingerprint: traderDevKeys.fingerprintSha256,
            hwidSignalHash: traderDevKeys.hwidSignalHash,
            proofTimestampMs: ts,
            proofNonce: nonce,
          }),
          'utf8',
        ),
        traderDevKeys.privateKey,
      )
      .toString('base64');

    const act = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        deviceLabel: 'TRADER-REL-VPS',
        devicePublicKeyPem: traderDevKeys.publicKeyPem,
        hwidSignalHash: traderDevKeys.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: ts,
        proofNonce: nonce,
        proofSignatureEd25519: proofSig,
      });
    expect(act.status).toBe(201);
    traderDeviceId = act.body.data.deviceId as string;
    traderDeviceToken = act.body.data.deviceAccessToken as string;

    const regMt5 = await request(app)
      .post('/api/v1/mt5/accounts')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5Login: '55443322',
        brokerName: 'Exness',
        brokerServer: 'Exness-MT5Real14',
        accountMode: 'REAL',
      });
    expect(regMt5.status).toBe(201);
    traderMt5Id = regMt5.body.data.id as string;

    const ownBody = {
      mt5Login: '55443322',
      brokerName: 'Exness',
      brokerServer: 'Exness-MT5Real14',
      accountMode: 'REAL',
      accountCurrency: 'USD',
      balance: 15000,
      equity: 15000,
    };
    const ownSig = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: ownBody,
    });
    const ownRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(ownSig.headers)
      .send(ownSig.rawBodyStr);
    expect(ownRes.status).toBe(200);

    // Submit START_AUTO_TRADE job
    const jobSub = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5Id,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: `rel-uncertain-order-${Date.now()}`,
      });
    expect(jobSub.status).toBe(201);
    const jobId = jobSub.body.data.jobId as string;

    // 1. Agent polls (QUEUED -> DELIVERED)
    const poll1 = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const poll1Res = await request(app)
      .post('/api/v1/agent/poll')
      .set(poll1.headers)
      .send(poll1.rawBodyStr);
    expect(poll1Res.status).toBe(200);
    expect(poll1Res.body.data.jobs.some((j: { jobId: string }) => j.jobId === jobId)).toBe(true);

    // 2. Agent acknowledges (DELIVERED -> VALIDATING)
    const ackSig = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: `/api/v1/agent/jobs/${jobId}/ack`,
      bodyObj: { enterValidating: true },
    });
    const ackRes = await request(app)
      .post(`/api/v1/agent/jobs/${jobId}/ack`)
      .set(ackSig.headers)
      .send(ackSig.rawBodyStr);
    expect(ackRes.status).toBe(200);

    // 3. Agent acquires synchronous Cloud CAS fence (VALIDATING -> EXECUTING)
    const start1 = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: `/api/v1/agent/jobs/${jobId}/start`,
      bodyObj: {},
    });
    const start1Res = await request(app)
      .post(`/api/v1/agent/jobs/${jobId}/start`)
      .set(start1.headers)
      .send(start1.rawBodyStr);
    expect(start1Res.status).toBe(200);

    // Duplicate /start while EXECUTING is idempotent (writes zero extra EXECUTING transition events)
    const startDup = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: `/api/v1/agent/jobs/${jobId}/start`,
      bodyObj: {},
    });
    const startDupRes = await request(app)
      .post(`/api/v1/agent/jobs/${jobId}/start`)
      .set(startDup.headers)
      .send(startDup.rawBodyStr);
    expect(startDupRes.status).toBe(200);
    await withTenantContext(pool, traderId, async ({ client }) => {
      const evCnt = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt FROM public.execution_job_events WHERE job_id = $1 AND to_status = 'EXECUTING'`,
        [jobId],
      );
      expect(evCnt.rows[0]!.cnt).toBe(1);
    });

    // 4. Simulate MT5/network timeout while EXECUTING: age started_at & expires_at and run sweepTimedOutJobs()
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `UPDATE public.execution_jobs
            SET started_at = NOW() - INTERVAL '10 minutes',
                expires_at = NOW() - INTERVAL '5 minutes'
          WHERE id = $1`,
        [jobId],
      );
    });

    const sweeper1 = new TradingJobService(pool);
    await sweeper1.sweepTimedOutJobs();

    // Job MUST transition to UNKNOWN (reconciliation_required = true), NEVER auto-requeued, and /start from UNKNOWN MUST be blocked (409)!
    const startFromUnknown = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: `/api/v1/agent/jobs/${jobId}/start`,
      bodyObj: {},
    });
    const startFromUnknownRes = await request(app)
      .post(`/api/v1/agent/jobs/${jobId}/start`)
      .set(startFromUnknown.headers)
      .send(startFromUnknown.rawBodyStr);
    expect(startFromUnknownRes.status).toBe(409);
    expect([
      'INVALID_JOB_STATE_FOR_START',
      'JOB_ALREADY_CANCELLED_OR_EXPIRED',
    ]).toContain(startFromUnknownRes.body.error.code);
    await withTenantContext(pool, traderId, async ({ client }) => {
      const row = await client.query<{ status: string; reconciliation_required: boolean }>(
        `SELECT status, reconciliation_required FROM public.execution_jobs WHERE id = $1`,
        [jobId],
      );
      expect(row.rows[0]!.status).toBe('UNKNOWN');
      expect(row.rows[0]!.reconciliation_required).toBe(true);
    });

    // Polling after crash/restart does NOT re-deliver the UNKNOWN job as a new trade
    const pollAfterTimeout = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const pollAfterRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(pollAfterTimeout.headers)
      .send(pollAfterTimeout.rawBodyStr);
    expect(pollAfterRes.status).toBe(200);
    expect(pollAfterRes.body.data.jobs.some((j: { jobId: string }) => j.jobId === jobId)).toBe(
      false,
    );

    // 5. Worker restart simulation: running a second TradingJobService instance sweeper is 100% idempotent
    const sweeperAfterRestart = new TradingJobService(pool);
    await sweeperAfterRestart.sweepTimedOutJobs();

    // 6. Agent reconnects, inspects local MT5 deal history, and reconciles UNKNOWN -> SUCCEEDED
    const reconcileBody = {
      status: 'SUCCEEDED',
      resultSummary: { reconciledFromMt5Terminal: true, verifiedMt5DealTicket: 90123456 },
    };
    const reconcileSig = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: `/api/v1/agent/jobs/${jobId}/complete`,
      bodyObj: reconcileBody,
    });
    const reconcileRes = await request(app)
      .post(`/api/v1/agent/jobs/${jobId}/complete`)
      .set(reconcileSig.headers)
      .send(reconcileSig.rawBodyStr);
    expect(reconcileRes.status).toBe(200);

    await withTenantContext(pool, traderId, async ({ client }) => {
      const settled = await client.query<{ status: string; reconciliation_required: boolean }>(
        `SELECT status, reconciliation_required FROM public.execution_jobs WHERE id = $1`,
        [jobId],
      );
      expect(settled.rows[0]!.status).toBe('SUCCEEDED');
      expect(settled.rows[0]!.reconciliation_required).toBe(false);
    });
  });

  it('03. enforces DRAIN_AND_PROTECT on subscription expiration (blocks new trade jobs & restricts Agent lease while keeping protective STOP_AUTO_TRADE & Kill-Switch operational)', async () => {
    // Expire Trader's active subscription past wall-clock end & run sweeper twice (restart idempotency)
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `UPDATE public.subscriptions
            SET current_period_start = NOW() - INTERVAL '32 days',
                current_period_end = NOW() - INTERVAL '2 hours',
                grace_period_ends_at = NULL
          WHERE user_id = $1 AND status = 'ACTIVE'`,
        [traderId],
      );
    });

    const billingWorker1 = new BillingService(pool);
    const sweep1 = await billingWorker1.sweepExpiredSubscriptions('rel-sweep-1');
    expect(sweep1).toBe(1);

    // Simulating worker restart: second sweep must be a safe no-op (0)
    const billingWorker2 = new BillingService(pool);
    const sweep2 = await billingWorker2.sweepExpiredSubscriptions('rel-sweep-2');
    expect(sweep2).toBe(0);

    // 1. Agent polling immediately receives restricted lease (canExecuteNewTrades = false) without closing open positions
    const pollExpired = signAgentHeaders({
      privateKey: traderDevKeys.privateKey,
      deviceId: traderDeviceId,
      accessToken: traderDeviceToken,
      hwidSignalHash: traderDevKeys.hwidSignalHash,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      bodyObj: {},
    });
    const pollRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(pollExpired.headers)
      .send(pollExpired.rawBodyStr);
    expect(pollRes.status).toBe(200);
    expect(pollRes.body.data.signedEntitlementLease.payload.canExecuteNewTrades).toBe(false);

    // 2. Submitting a new START_AUTO_TRADE job on an expired subscription is blocked (403)
    const blockedStart = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5Id,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: `blocked-expired-start-${Date.now()}`,
      });
    expect(blockedStart.status).toBe(403);

    // 3. Protective STOP_AUTO_TRADE and Emergency Kill-Switch MUST remain operational even while EXPIRED!
    const protectiveStop = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5Id,
        jobType: 'STOP_AUTO_TRADE',
        idempotencyKey: `allowed-expired-stop-${Date.now()}`,
      });
    expect(protectiveStop.status).toBe(201);

    const emergencyKill = await request(app)
      .post('/api/v1/trading/kill-switch')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5Id,
        action: 'ACTIVATE',
        scope: 'BOT_POSITIONS_ONLY',
        reason: 'Customer emergency stop after subscription expiry',
      });
    expect([200, 201]).toContain(emergencyKill.status);
  });

  it('04. guarantees PostgreSQL transaction rollback atomicity on mid-flight errors and fails closed on readiness probe during DB disconnection', async () => {
    const beforeMt5Cnt = await withTenantContext(pool, traderId, async ({ client }) => {
      const r = await client.query<{ cnt: number }>(
        `SELECT COUNT(*)::int AS cnt FROM public.mt5_accounts WHERE user_id = $1`,
        [traderId],
      );
      return r.rows[0]!.cnt;
    });

    // Simulate mid-transaction crash inside withTenantContext -> must cleanly ROLLBACK
    await expect(
      withTenantContext(pool, traderId, async ({ client }) => {
        await client.query(
          `UPDATE public.mt5_accounts SET broker_name = 'TransientUncommittedWrite' WHERE id = $1`,
          [traderMt5Id],
        );
        throw new Error('Simulated mid-transaction worker crash');
      }),
    ).rejects.toThrow('Simulated mid-transaction worker crash');

    const afterCheck = await withTenantContext(pool, traderId, async ({ client }) => {
      const r = await client.query<{ broker_name: string; cnt: number }>(
        `SELECT broker_name, (SELECT COUNT(*)::int FROM public.mt5_accounts WHERE user_id = $1) AS cnt
           FROM public.mt5_accounts WHERE id = $2`,
        [traderId, traderMt5Id],
      );
      return r.rows[0]!;
    });
    expect(afterCheck.cnt).toBe(beforeMt5Cnt);
    expect(afterCheck.broker_name).toBe('Exness');

    // Simulate DB outage on a separate dead pool -> /health/ready fails closed (500/503), while primary pool /health/ready recovers 200 OK
    const deadPool = new pg.Pool({
      host: '127.0.0.1',
      port: 59999,
      user: 'app_login',
      password: 'none',
      database: 'unreachable_db',
      connectionTimeoutMillis: 300,
    });
    const isolatedAppWithDeadDb = createApp({ pool: deadPool });
    try {
      const deadReady = await request(isolatedAppWithDeadDb).get('/health/ready');
      expect(deadReady.status).toBeGreaterThanOrEqual(500);
    } finally {
      await deadPool.end();
    }

    const healthyReady = await request(app).get('/health/ready');
    expect(healthyReady.status).toBe(200);
    expect(healthyReady.body.status).toBe('READY');

    const auditChain = await verifyAuditHashChain(pool);
    expect(auditChain.valid).toBe(true);
  });
});
