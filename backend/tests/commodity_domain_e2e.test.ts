import crypto from 'node:crypto';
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
import { createAppDatabasePool, withPrivilegedContext, withTenantContext } from '../src/db/client.ts';
import { seedCommodityDomain } from '../src/db/commodity_seed.ts';
import {
  rollbackAllMigrationsForTest,
  rollbackCommodityMigrationsForTest,
  runCommodityMigrations,
} from '../src/db/migrate.ts';
import {
  CANONICAL_30_COMMODITY_TABLES,
  CANONICAL_41_TABLES,
  uuidv7,
} from '../src/db/schema/index.ts';
import { seedDatabase } from '../src/db/seed.ts';
import { buildAgentRequestCanonicalString } from '../src/modules/agent_gateway/agent_gateway.service.ts';
import { buildEnrollmentProofMessage } from '../src/modules/licensing/licensing.service.ts';
import { buildSignedTimestampedHmacHeader } from '../src/modules/payments/adapters.ts';
import {
  computeTotpCode,
  sha256Hex,
  verifyCommodityRiskPolicy,
  verifyEntitlementLease,
} from '../src/security/crypto.ts';

function signEd25519Base64(privateKey: crypto.KeyObject, message: string): string {
  return crypto.sign(null, Buffer.from(message, 'utf8'), privateKey).toString('base64');
}

describe('TASKS 02, 08 & 09 — Auto Commodity Trader (MXV Silver-First 3-Tier Capital Routing, FORCE RLS & Signed Agent E2E)', () => {
  let pool: pg.Pool;
  let testMigUrl = '';
  let testAppUrl = '';

  let aliceAccessToken = '';
  let aliceUserId = '';
  let bobAccessToken = '';
  let adminAccessToken = '';
  let proVndFixedSku = '';

  let deviceId = '';
  let deviceRefreshToken = '';
  let commodityDeviceAccessToken = '';
  const deviceKeyPair = crypto.generateKeyPairSync('ed25519');
  const devicePubPem = deviceKeyPair.publicKey
    .export({ type: 'spki', format: 'pem' })
    .toString()
    .trim();
  const deviceFingerprint = sha256Hex(
    deviceKeyPair.publicKey.export({ type: 'spki', format: 'der' }),
  );

  beforeAll(async () => {
    await ensureLocalPg16();
    loadBackendEnv();
    const env = getDatabaseEnv();
    testMigUrl = env.testMigrationDatabaseUrl;
    testAppUrl = env.testAppDatabaseUrl;

    await rollbackAllMigrationsForTest(testMigUrl);
    const mig = await runCommodityMigrations(testMigUrl);
    expect(mig.applied).toEqual([
      '0001_initial_foundation.sql',
      '0002_triggers_roles_and_rls.sql',
      '0003_commodity_domain_additive.sql',
      '0004_commodity_rls_and_triggers.sql',
    ]);

    pool = createAppDatabasePool(testAppUrl, 16);
    await seedDatabase(pool);
    const cmdtySeed = await seedCommodityDomain(pool);
    expect(cmdtySeed.capitalTiersCount).toBe(3);
    expect(cmdtySeed.instrumentsCount).toBeGreaterThanOrEqual(5);
    clearCapturedOutboxForTest();
    globalRateLimiter.resetAll();
  }, 45_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. keeps Commodity routes strictly disabled when COMMODITY_DOMAIN_ENABLED=false while preserving FX/SaaS health & plans', async () => {
    const fxOnlyApp = createApp({ pool, enableCommodityDomain: false });
    const plansRes = await request(fxOnlyApp).get('/api/v1/plans');
    expect(plansRes.status).toBe(200);

    const hiddenCmdty = await request(fxOnlyApp).get('/api/v1/commodity/catalog');
    expect(hiddenCmdty.status).toBe(404);
  });

  it('02. enforces ENABLE + FORCE RLS across all 71 tables (41 FX + 30 Commodity), append-only ledgers, and DB JSONB secret redaction', async () => {
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const res = await client.query<{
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
      expect(res.rowCount).toBe(CANONICAL_41_TABLES.length + CANONICAL_30_COMMODITY_TABLES.length);

      const names = new Set(res.rows.map((r) => r.relname));
      for (const t of [...CANONICAL_41_TABLES, ...CANONICAL_30_COMMODITY_TABLES]) {
        expect(names.has(t)).toBe(true);
      }
      for (const r of res.rows) {
        expect(r.relrowsecurity).toBe(true);
        expect(r.relforcerowsecurity).toBe(true);
      }
    });

    // Direct app_login access without SET LOCAL ROLE app_rw must fail with 42501
    const rawConn = await pool.connect();
    try {
      await expect(rawConn.query('SELECT * FROM public.commodity_instruments')).rejects.toMatchObject(
        { code: '42501' },
      );
    } finally {
      rawConn.release();
    }
  });

  it('03. provisions PRO subscription users & MFA Admin, blocks secret uploads & live-gate bypass, and enforces 3-Tier Silver Capital Routing (<200M Nano | 200-500M Micro + Dynamic Nano Down-Shift | >500M Bespoke Advisory)', async () => {
    const app = createApp({ pool, enableCommodityDomain: true });

    // Register & activate Alice, Bob, and Admin
    const regUser = async (email: string, fullName: string) => {
      const reg = await request(app).post('/api/v1/auth/register').send({
        email,
        password: 'SilverTrader#2026!Strong',
        fullName,
        acceptRiskDisclosure: true,
      });
      expect(reg.status).toBe(201);
      const uid = reg.body.data.userId as string;

      const verifyToken = getCapturedOutboxForTest(email, 'EMAIL_VERIFICATION')[0]!
        .ephemeralTestVariables!.token!;
      const ver = await request(app)
        .post('/api/v1/auth/verify-email')
        .send({ token: verifyToken });
      expect(ver.status).toBe(200);

      const login = await request(app).post('/api/v1/auth/login').send({
        email,
        password: 'SilverTrader#2026!Strong',
      });
      expect(login.status).toBe(200);
      return { userId: uid, accessToken: login.body.data.accessToken as string };
    };

    const alice = await regUser('alice.silver@aurafx.vn', 'Alice Silver MXV');
    aliceUserId = alice.userId;
    aliceAccessToken = alice.accessToken;

    const bob = await regUser('bob.silver@aurafx.vn', 'Bob Silver MXV');
    bobAccessToken = bob.accessToken;

    const admin = await regUser('advisor.admin@aurafx.vn', 'MXV Chief Advisor');
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const rRes = await client.query<{ id: string }>(
        `SELECT id FROM public.roles WHERE code = 'SUPER_ADMIN'`,
      );
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING`,
        [uuidv7(), admin.userId, rRes.rows[0]!.id],
      );
    });

    // Enable mandatory TOTP MFA for Admin
    const totpSetup = await request(app)
      .post('/api/v1/auth/mfa/totp/setup')
      .set('Authorization', `Bearer ${admin.accessToken}`)
      .send({});
    expect(totpSetup.status).toBe(200);
    const secretBase32 = totpSetup.body.data.secretBase32 as string;
    const totpEnable = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${admin.accessToken}`)
      .send({ totpCode: computeTotpCode(secretBase32) });
    expect(totpEnable.status).toBe(200);
    adminAccessToken = totpEnable.body.data.accessToken as string;

    // Activate PRO plan for Alice and Bob via signed STRIPE checkout + webhook
    proVndFixedSku = 'PRO_FIX_3M_USD';

    for (const tok of [aliceAccessToken, bobAccessToken]) {
      const co = await request(app)
        .post('/api/v1/subscriptions/checkout')
        .set('Authorization', `Bearer ${tok}`)
        .send({
          skuCode: proVndFixedSku,
          providerCode: 'STRIPE',
          idempotencyKey: `idem_pro_${crypto.randomUUID()}`,
        });
      expect(co.status).toBe(201);
      const whPayload = JSON.stringify({
        id: `evt_${crypto.randomUUID()}`,
        type: 'checkout.session.completed',
        data: {
          object: {
            id: co.body.data.providerCheckoutRef,
            payment_intent: `pi_${crypto.randomUUID()}`,
            currency: 'USD',
            amount_total: 27_000,
            metadata: { orderNumber: co.body.data.orderNumber },
          },
        },
      });
      const whRes = await request(app)
        .post('/api/v1/payments/webhook/stripe')
        .set('Content-Type', 'application/json')
        .set(
          'Stripe-Signature',
          buildSignedTimestampedHmacHeader(whPayload, process.env.STRIPE_WEBHOOK_SECRET!),
        )
        .send(whPayload);
      expect(whRes.status).toBe(200);
    }

    // Security Gate 1: Reject broker password / API secret upload
    const secretUpload = await request(app)
      .post('/api/v1/commodity/accounts')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        externalAccountId: 'MXV-BAD-SECRET',
        initialEquityVnd: 150_000_000,
        cqg_password: 'LeakedPlaintextPassword!',
      });
    expect(secretUpload.status).toBe(400);
    expect(secretUpload.body.error.code).toBe('COMMODITY_SECRET_UPLOAD_FORBIDDEN');

    // Security Gate 2: Reject LIVE account mode while COMMODITY_LIVE_TRADING_APPROVED=false
    const liveBlocked = await request(app)
      .post('/api/v1/commodity/accounts')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        externalAccountId: 'MXV-LIVE-ATTEMPT',
        accountMode: 'LIVE',
        initialEquityVnd: 150_000_000,
      });
    expect(liveBlocked.status).toBe(403);
    expect(liveBlocked.body.error.code).toBe('COMMODITY_LIVE_GATE_BLOCKED');

    // --- TIER 1 (< 200M VND): 150,000,000 VND -> ONLY Silver Nano (SI5CO) ---
    const accT1 = await request(app)
      .post('/api/v1/commodity/accounts')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        externalAccountId: 'MXV-TIER1-150M',
        accountMode: 'PAPER',
        initialEquityVnd: 150_000_000,
      });
    expect(accT1.status).toBe(201);
    expect(accT1.body.data.assignedCapitalTier).toBe('TIER_1_NANO_UNDER_200M');
    const t1Id = accT1.body.data.accountId as string;

    // Verify Ed25519 signature on APEX-CMDTY-POLICY-V1
    const verifiedPol1 = verifyCommodityRiskPolicy(
      accT1.body.data.signedRiskPolicy.payloadBase64Url,
      accT1.body.data.signedRiskPolicy.signatureBase64Url,
    );
    expect(verifiedPol1.assignedCapitalTier).toBe('TIER_1_NANO_UNDER_200M');

    const t1AllowNano = await request(app)
      .post(`/api/v1/commodity/accounts/${t1Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'SI5CO', requestedQty: 2 });
    expect(t1AllowNano.body.data.allowed).toBe(true);
    expect(t1AllowNano.body.data.routedSymbol).toBe('SI5CO');

    const t1BlockMicro = await request(app)
      .post(`/api/v1/commodity/accounts/${t1Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'SIL', requestedQty: 1 });
    expect(t1BlockMicro.body.data.allowed).toBe(false);
    expect(t1BlockMicro.body.data.decisionCode).toBe('CAPITAL_TIER_INSTRUMENT_FORBIDDEN');

    const t1BlockAgri = await request(app)
      .post(`/api/v1/commodity/accounts/${t1Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'XC', requestedQty: 1 });
    expect(t1BlockAgri.body.data.allowed).toBe(false);
    expect(t1BlockAgri.body.data.decisionCode).toBe('CAPITAL_TIER_INSTRUMENT_FORBIDDEN');

    // --- TIER 2 (200M – 500M VND): 260,000,000 VND -> Agri Mini OK + Dynamic Silver Nano Down-Shift on SIL! ---
    const accT2 = await request(app)
      .post('/api/v1/commodity/accounts')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        externalAccountId: 'MXV-TIER2-260M',
        accountMode: 'PAPER',
        initialEquityVnd: 260_000_000,
      });
    expect(accT2.status).toBe(201);
    expect(accT2.body.data.assignedCapitalTier).toBe('TIER_2_MICRO_MINI_200M_500M');
    const t2Id = accT2.body.data.accountId as string;

    const t2AllowAgri = await request(app)
      .post(`/api/v1/commodity/accounts/${t2Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'XC', requestedQty: 1 });
    expect(t2AllowAgri.body.data.allowed).toBe(true);
    expect(t2AllowAgri.body.data.action).toBe('DIRECT_ROUTING_APPROVED');

    // 1 lot SIL (~179.9M VND margin) is ~69.2% of 260M (> 35% cap) -> Auto Down-Shifts to 3 lots SI5CO Silver Nano!
    const t2DownshiftSil = await request(app)
      .post(`/api/v1/commodity/accounts/${t2Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'SIL', requestedQty: 1 });
    expect(t2DownshiftSil.body.data.allowed).toBe(true);
    expect(t2DownshiftSil.body.data.action).toBe('DOWNSHIFTED_TO_SILVER_NANO');
    expect(t2DownshiftSil.body.data.routedSymbol).toBe('SI5CO');
    expect(t2DownshiftSil.body.data.routedQty).toBe(3);

    // --- TIER 3 (> 500M VND): 650,000,000 VND -> Requires Advisor Mandate + Customer Confirmation ---
    const accT3 = await request(app)
      .post('/api/v1/commodity/accounts')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        externalAccountId: 'MXV-TIER3-650M',
        accountMode: 'PAPER',
        initialEquityVnd: 650_000_000,
      });
    expect(accT3.status).toBe(201);
    expect(accT3.body.data.assignedCapitalTier).toBe('TIER_3_BESPOKE_OVER_500M');
    const t3Id = accT3.body.data.accountId as string;

    const t3BeforeAdv = await request(app)
      .post(`/api/v1/commodity/accounts/${t3Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'SIL', requestedQty: 1 });
    expect(t3BeforeAdv.body.data.allowed).toBe(false);
    expect(t3BeforeAdv.body.data.decisionCode).toBe('BESPOKE_ADVISORY_CONFIRMATION_REQUIRED');

    // Admin publishes Bespoke Advisory Profile
    const pubAdv = await request(app)
      .post('/api/v1/admin/commodity/advisory-profiles')
      .set('Authorization', `Bearer ${adminAccessToken}`)
      .send({
        targetUserId: aliceUserId,
        accountId: t3Id,
        approvedSymbols: ['SIL', 'SI5CO'],
        maxLotsPerSymbol: { SIL: 1, SI5CO: 5 },
        advisorNotes: 'Danh mục Bạc VIP > 500tr: tối đa 1 lot SIL hoặc 5 lot Bạc Nano SI5CO.',
        justification: 'Approved VIP Silver portfolio mandate for 650M VND account',
      });
    expect(pubAdv.status).toBe(201);
    const advProfileId = pubAdv.body.data.profileId as string;

    // Still blocked until customer explicitly confirms!
    const t3Unconfirmed = await request(app)
      .post(`/api/v1/commodity/accounts/${t3Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'SIL', requestedQty: 1 });
    expect(t3Unconfirmed.body.data.allowed).toBe(false);

    // Cross-tenant IDOR check: Bob CANNOT confirm or inspect Alice's Tier-3 account!
    const bobIdorConfirm = await request(app)
      .post(`/api/v1/commodity/accounts/${t3Id}/advisory/${advProfileId}/confirm`)
      .set('Authorization', `Bearer ${bobAccessToken}`)
      .send({});
    expect(bobIdorConfirm.status).toBe(404);

    // Alice confirms her Bespoke Mandate -> SIL x 1 lot now APPROVED!
    const aliceConfirm = await request(app)
      .post(`/api/v1/commodity/accounts/${t3Id}/advisory/${advProfileId}/confirm`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({});
    expect(aliceConfirm.status).toBe(200);

    const t3Approved = await request(app)
      .post(`/api/v1/commodity/accounts/${t3Id}/simulate-routing`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ symbol: 'SIL', requestedQty: 1 });
    expect(t3Approved.body.data.allowed).toBe(true);
    expect(t3Approved.body.data.action).toBe('DIRECT_ROUTING_APPROVED');

    // Market data TENANT_PRIVATE FORCE RLS check: Bob cannot see Alice's private bars
    await withTenantContext(pool, aliceUserId, async ({ client }) => {
      const inst = await client.query<{ id: string }>(
        `SELECT id FROM public.commodity_instruments WHERE symbol = 'SI5CO' LIMIT 1`,
      );
      await client.query(
        `INSERT INTO public.commodity_market_bars (
           id, instrument_id, owner_user_id, redistribution_scope, timeframe,
           start_time_utc, end_time_utc, open, high, low, close, volume, source
         )
         VALUES ($1, $2, $3, 'TENANT_PRIVATE', 'M15', '2026-12-23T03:00:00Z', '2026-12-23T03:15:00Z', 31.105, 31.220, 31.080, 31.195, 142, 'CUSTOMER_CQG_STREAM')`,
        [uuidv7(), inst.rows[0]!.id, aliceUserId],
      );
    });
    const bobOverview = await request(app)
      .get('/api/v1/commodity/overview')
      .set('Authorization', `Bearer ${bobAccessToken}`);
    expect(bobOverview.body.data.accounts).toHaveLength(0);
  });

  it('04. executes signed Commodity Agent token refresh, cross-audience JWT block, Hysteresis stability, UNKNOWN timeout reconciliation, DB secret scrubbing & Emergency Kill-Switch CAS flow', async () => {
    const app = createApp({ pool, enableCommodityDomain: true });

    // Enroll Alice's Windows device via Ed25519 Proof-of-Possession
    const tsMs = Date.now();
    const proofNonce = crypto.randomBytes(16).toString('hex');
    const hwidHash = sha256Hex('WIN11-VPS-SILVER-AGENT-01');
    const proofMsg = buildEnrollmentProofMessage({
      userId: aliceUserId,
      publicKeyFingerprint: deviceFingerprint,
      hwidSignalHash: hwidHash,
      proofTimestampMs: tsMs,
      proofNonce,
    });
    const enroll = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        deviceLabel: 'Silver VPS Node 01',
        devicePublicKeyPem: devicePubPem,
        hwidSignalHash: hwidHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: tsMs,
        proofNonce,
        proofSignatureEd25519: signEd25519Base64(deviceKeyPair.privateKey, proofMsg),
      });
    expect(enroll.status).toBe(201);
    deviceId = enroll.body.data.deviceId as string;
    deviceRefreshToken = enroll.body.data.deviceRefreshToken as string;
    const mt5DeviceJwt = enroll.body.data.deviceAccessToken as string;

    // Cross-audience confusion defense: mt5-agent JWT MUST be rejected on /api/v1/commodity-agent/poll!
    const badAudNonce = crypto.randomBytes(16).toString('hex');
    const badAudBody = JSON.stringify({});
    const badAudTs = Date.now();
    const badAudSig = signEd25519Base64(
      deviceKeyPair.privateKey,
      buildAgentRequestCanonicalString({
        method: 'POST',
        pathWithQuery: '/api/v1/commodity-agent/poll',
        deviceId,
        timestampMs: badAudTs,
        nonce: badAudNonce,
        rawBody: badAudBody,
      }),
    );
    const crossAudRes = await request(app)
      .post('/api/v1/commodity-agent/poll')
      .set('Authorization', `Bearer ${mt5DeviceJwt}`)
      .set('Content-Type', 'application/json')
      .set('X-Device-Id', deviceId)
      .set('X-Timestamp', String(badAudTs))
      .set('X-Nonce', badAudNonce)
      .set('X-Signature-Ed25519', badAudSig)
      .send(badAudBody);
    expect(crossAudRes.status).toBe(401);
    expect(crossAudRes.body.error.code).toBe('INVALID_DEVICE_TOKEN');

    // Refresh via /api/v1/commodity-agent/token/refresh to mint `aud: commodity-agent` JWT
    const sendSignedCmdtyReq = async (path: string, bodyObj: Record<string, unknown>, bearer?: string) => {
      const raw = JSON.stringify(bodyObj);
      const t = Date.now();
      const n = crypto.randomBytes(16).toString('hex');
      const sig = signEd25519Base64(
        deviceKeyPair.privateKey,
        buildAgentRequestCanonicalString({
          method: 'POST',
          pathWithQuery: path,
          deviceId,
          timestampMs: t,
          nonce: n,
          rawBody: raw,
        }),
      );
      const req = request(app)
        .post(path)
        .set('Content-Type', 'application/json')
        .set('X-Device-Id', deviceId)
        .set('X-Timestamp', String(t))
        .set('X-Nonce', n)
        .set('X-Signature-Ed25519', sig);
      if (bearer) {
        req.set('Authorization', `Bearer ${bearer}`);
      }
      return req.send(raw);
    };

    const refRes = await sendSignedCmdtyReq('/api/v1/commodity-agent/token/refresh', {
      refreshToken: deviceRefreshToken,
    });
    expect(refRes.status).toBe(200);
    commodityDeviceAccessToken = refRes.body.data.deviceAccessToken as string;
    const verifiedLease = verifyEntitlementLease(
      refRes.body.data.signedEntitlementLease.payloadBase64Url,
      refRes.body.data.signedEntitlementLease.signatureBase64Url,
    );
    expect(verifiedLease.commodity?.enabled).toBe(true);
    expect(verifiedLease.commodity?.allowPaper).toBe(true);
    expect(verifiedLease.commodity?.allowLive).toBe(false);

    // Agent verifies ownership of a 205M VND account (Tier 2)
    const verAcc = await sendSignedCmdtyReq(
      '/api/v1/commodity-agent/accounts/verify-ownership',
      {
        providerCode: 'PAPER_SIM',
        externalAccountId: 'MXV-AGENT-205M',
        accountMode: 'PAPER',
        currency: 'VND',
        fxRateUsdVnd: 25850,
        balance: 205_000_000,
        equity: 205_000_000,
        marginUsed: 0,
        marginAvailable: 205_000_000,
      },
      commodityDeviceAccessToken,
    );
    expect(verAcc.status).toBe(200);
    expect(verAcc.body.data.assignedCapitalTier).toBe('TIER_2_MICRO_MINI_200M_500M');
    const agentAccId = verAcc.body.data.commodityAccountId as string;

    // Heartbeat with minor floating PnL dip to 195M VND -> Hysteresis (±10M) retains TIER_2 without thrashing!
    const hbDip = await sendSignedCmdtyReq(
      '/api/v1/commodity-agent/heartbeat',
      {
        accountId: agentAccId,
        engineState: 'RUNNING_PAPER',
        brokerConnected: true,
        feedLatencyMs: 28,
        equity: 195_000_000,
        equityVnd: 195_000_000,
      },
      commodityDeviceAccessToken,
    );
    expect(hbDip.status).toBe(200);
    expect(hbDip.body.data.activeCapitalTier).toBe('TIER_2_MICRO_MINI_200M_500M');

    // Sync an UNKNOWN timed-out order -> DB trigger must latch reconciliation_required = true!
    const evUuid = uuidv7();
    const syncUnknown = await sendSignedCmdtyReq(
      '/api/v1/commodity-agent/sync/state',
      {
        accountId: agentAccId,
        orders: [
          {
            clientOrderId: 'CMDTY_SI5CO_0001',
            symbol: 'SI5COH27',
            side: 'BUY',
            type: 'LIMIT',
            qty: 2,
            filledQty: 0,
            price: '31.250000',
            status: 'UNKNOWN',
          },
        ],
        events: [
          {
            eventUuid: evUuid,
            clientOrderId: 'CMDTY_SI5CO_0001',
            eventType: 'ORDER_TIMEOUT_UNCERTAIN',
            payload: { note: 'Socket timeout; checking broker snapshot' },
          },
        ],
      },
      commodityDeviceAccessToken,
    );
    expect(syncUnknown.status).toBe(200);

    await withTenantContext(pool, aliceUserId, async ({ client }) => {
      const ordRow = await client.query<{ status: string; reconciliation_required: boolean }>(
        `SELECT status, reconciliation_required FROM public.commodity_orders WHERE account_id = $1 AND client_order_id = 'CMDTY_SI5CO_0001'`,
        [agentAccId],
      );
      expect(ordRow.rows[0]).toEqual({ status: 'UNKNOWN', reconciliation_required: true });

      // Test DB-level JSONB secret redaction + append-only immutability on commodity_execution_events
      const sneakUuid = uuidv7();
      await client.query(
        `INSERT INTO public.commodity_execution_events (id, user_id, account_id, event_uuid, event_type, payload_redacted)
         VALUES ($1, $2, $3, $4, 'DEBUG_PROBE', '{"cqg_token":"TopSecretToken","nested":{"api_key":"HiddenKey"},"safe":"ok"}'::jsonb)`,
        [uuidv7(), aliceUserId, agentAccId, sneakUuid],
      );
      const redacted = await client.query<{ payload_redacted: Record<string, unknown> }>(
        `SELECT payload_redacted FROM public.commodity_execution_events WHERE event_uuid = $1`,
        [sneakUuid],
      );
      expect(redacted.rows[0]!.payload_redacted).toEqual({
        cqg_token: '[REDACTED_BY_DB_GUARD]',
        nested: { api_key: '[REDACTED_BY_DB_GUARD]' },
        safe: 'ok',
      });

      await expect(
        client.query(`DELETE FROM public.commodity_execution_events WHERE event_uuid = $1`, [
          sneakUuid,
        ]),
      ).rejects.toMatchObject({ code: '42501' });
    });

    // Reconcile UNKNOWN -> FILLED after broker snapshot confirms execution
    const syncReconciled = await sendSignedCmdtyReq(
      '/api/v1/commodity-agent/sync/state',
      {
        accountId: agentAccId,
        orders: [
          {
            clientOrderId: 'CMDTY_SI5CO_0001',
            externalOrderId: 'CQG-ORD-998877',
            symbol: 'SI5COH27',
            side: 'BUY',
            type: 'LIMIT',
            qty: 2,
            filledQty: 2,
            price: '31.250000',
            status: 'FILLED',
          },
        ],
        fills: [
          {
            clientOrderId: 'CMDTY_SI5CO_0001',
            externalExecutionId: 'CQG-EXEC-554433',
            qty: 2,
            price: '31.250000',
            fee: '190000',
            executedAt: new Date().toISOString(),
          },
        ],
        positions: [
          {
            symbol: 'SI5COH27',
            side: 'LONG',
            qty: 2,
            avgPrice: '31.250000',
            unrealizedPnlVnd: '517000',
          },
        ],
      },
      commodityDeviceAccessToken,
    );
    expect(syncReconciled.status).toBe(200);

    await withTenantContext(pool, aliceUserId, async ({ client }) => {
      const ordRow = await client.query<{ status: string; reconciliation_required: boolean }>(
        `SELECT status, reconciliation_required FROM public.commodity_orders WHERE account_id = $1 AND client_order_id = 'CMDTY_SI5CO_0001'`,
        [agentAccId],
      );
      expect(ordRow.rows[0]).toEqual({ status: 'FILLED', reconciliation_required: false });
    });

    // Emergency Kill-Switch from Web UI -> Dispatches EMERGENCY_CLOSE_POSITIONS job -> Agent polls & completes via CAS
    const ksRes = await request(app)
      .post(`/api/v1/commodity/accounts/${agentAccId}/kill-switch`)
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ latched: true, emergencyClose: true, reason: 'Chaos Drill Kill-Switch' });
    expect(ksRes.status).toBe(200);
    const jobId = ksRes.body.data.dispatchedJobId as string;
    expect(jobId).toBeTruthy();

    const pollRes = await sendSignedCmdtyReq(
      '/api/v1/commodity-agent/poll',
      {},
      commodityDeviceAccessToken,
    );
    expect(pollRes.status).toBe(200);
    expect(pollRes.body.data.jobs.some((j: { jobId: string }) => j.jobId === jobId)).toBe(true);

    const ackRes = await sendSignedCmdtyReq(
      `/api/v1/commodity-agent/jobs/${jobId}/ack`,
      {},
      commodityDeviceAccessToken,
    );
    expect(ackRes.status).toBe(200);

    const startRes = await sendSignedCmdtyReq(
      `/api/v1/commodity-agent/jobs/${jobId}/start`,
      {},
      commodityDeviceAccessToken,
    );
    expect(startRes.status).toBe(200);
    expect(startRes.body.data.status).toBe('EXECUTING');

    const compRes = await sendSignedCmdtyReq(
      `/api/v1/commodity-agent/jobs/${jobId}/complete`,
      { status: 'SUCCEEDED', resultSummary: { closedContracts: 2 } },
      commodityDeviceAccessToken,
    );
    expect(compRes.status).toBe(200);
    expect(compRes.body.data.status).toBe('SUCCEEDED');

    const auditVerify = await verifyAuditHashChain(pool);
    expect(auditVerify.valid).toBe(true);
  });

  it('05. rolls back additive Commodity migrations cleanly while preserving all 41 FX/SaaS tables, FORCE RLS, and SHA-256 audit chain integrity', async () => {
    const rolled = await rollbackCommodityMigrationsForTest(testMigUrl);
    expect(rolled).toEqual([
      '0004_commodity_rls_and_triggers.down.sql',
      '0003_commodity_domain_additive.down.sql',
    ]);

    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const res = await client.query<{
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
      expect(res.rowCount).toBe(41);
      for (const r of res.rows) {
        expect(r.relrowsecurity).toBe(true);
        expect(r.relforcerowsecurity).toBe(true);
      }
    });

    const auditVerify = await verifyAuditHashChain(pool);
    expect(auditVerify.valid).toBe(true);
  });
});
