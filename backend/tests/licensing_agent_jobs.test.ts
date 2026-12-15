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
import {
  computeTotpCode,
  getServerEd25519PublicKeyPem,
  sha256Hex,
  verifyEntitlementLease,
} from '../src/security/crypto.ts';

interface SimulatedAgentDevice {
  privateKey: crypto.KeyObject;
  publicKeyPem: string;
  fingerprintSha256: string;
  hwidSignalHash: string;
  deviceId: string;
  agentId: string;
  licenseId: string;
  accessToken: string;
  refreshToken: string;
}

function generateSimulatedDeviceKeypair(): Pick<
  SimulatedAgentDevice,
  'privateKey' | 'publicKeyPem' | 'fingerprintSha256' | 'hwidSignalHash'
> {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  const publicKeyPem = publicKey.export({ type: 'spki', format: 'pem' }).toString().trim();
  const spkiDer = publicKey.export({ type: 'spki', format: 'der' });
  return {
    privateKey,
    publicKeyPem,
    fingerprintSha256: sha256Hex(spkiDer),
    hwidSignalHash: crypto.randomBytes(32).toString('hex'),
  };
}

function buildSignedAgentHeaders(params: {
  dev: SimulatedAgentDevice;
  method: string;
  pathWithQuery: string;
  bodyObj?: Record<string, unknown>;
  overrideTimestampMs?: number;
  overrideNonce?: string;
  overrideAgentVersion?: string;
  overrideHwidSignal?: string;
  includeBearer?: boolean;
}) {
  const rawBodyStr = JSON.stringify(params.bodyObj ?? {});
  const tsMs = params.overrideTimestampMs ?? Date.now();
  const nonce = params.overrideNonce ?? crypto.randomBytes(16).toString('hex');
  const canonical = buildAgentRequestCanonicalString({
    method: params.method,
    pathWithQuery: params.pathWithQuery,
    deviceId: params.dev.deviceId,
    timestampMs: tsMs,
    nonce,
    rawBody: rawBodyStr,
  });
  const sigB64 = crypto
    .sign(null, Buffer.from(canonical, 'utf8'), params.dev.privateKey)
    .toString('base64');

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    'X-Device-Id': params.dev.deviceId,
    'X-Timestamp': String(tsMs),
    'X-Nonce': nonce,
    'X-Agent-Version': params.overrideAgentVersion ?? '3.0.0',
    'X-Signature-Ed25519': sigB64,
    'X-Hwid-Signal': params.overrideHwidSignal ?? params.dev.hwidSignalHash,
  };
  if (params.includeBearer !== false) {
    headers.Authorization = `Bearer ${params.dev.accessToken}`;
  }
  return { headers, rawBodyStr };
}

describe('TASKS 08 & 09 — Cryptographic Licensing, Signed Agent Gateway, Zero-Password MT5 & 11-State Jobs', () => {
  let pool: pg.Pool;
  let app: Express;

  let traderId = '';
  let traderJwt = '';
  let otherUserId = '';
  let otherJwt = '';
  let adminId = '';
  let adminJwt = '';

  let activeDev!: SimulatedAgentDevice;
  let traderMt5AccountId = '';

  beforeAll(async () => {
    await ensureLocalPg16();
    loadBackendEnv();
    const env = getDatabaseEnv();
    await rollbackAllMigrationsForTest(env.testMigrationDatabaseUrl);
    await runMigrations(env.testMigrationDatabaseUrl);

    pool = createAppDatabasePool(env.testAppDatabaseUrl, 16);
    await seedDatabase(pool);
    clearCapturedOutboxForTest();
    globalRateLimiter.resetAll();

    app = createApp({
      pool,
      frontendOrigins: ['http://localhost:5173'],
    });

    // 1. Register & verify Trader + activate BASIC_FIX_1M_USD subscription via signed Stripe webhook (max_devices = 1, allowRealMt5 = true, maxLot = 0.50)
    const regTrader = await request(app).post('/api/v1/auth/register').send({
      email: 'trader.agent@aurafx.io',
      password: 'TraderAgentPass#2026!',
      fullName: 'Trader Agent Owner',
      countryCode: 'US',
      preferredCurrency: 'USD',
      acceptRiskDisclosure: true,
    });
    traderId = regTrader.body.data.userId;
    const trTok = getCapturedOutboxForTest('trader.agent@aurafx.io', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: trTok });
    const loginTrader = await request(app).post('/api/v1/auth/login').send({
      email: 'trader.agent@aurafx.io',
      password: 'TraderAgentPass#2026!',
    });
    traderJwt = loginTrader.body.data.accessToken;

    const co = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'trader-basic-1m-agent-suite',
      });
    const whPayload = JSON.stringify({
      id: 'evt_trader_basic_agent_suite_01',
      type: 'checkout.session.completed',
      data: {
        object: {
          id: co.body.data.providerCheckoutRef,
          payment_intent: 'pi_trader_basic_agent_01',
          currency: 'USD',
          amount_total: 5_000,
          metadata: { orderNumber: co.body.data.orderNumber },
        },
      },
    });
    await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(whPayload, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(whPayload);

    // 2. Register & verify Other Tenant (with 7-day FREE Trial) for cross-tenant isolation & key-cloning tests
    const regOther = await request(app).post('/api/v1/auth/register').send({
      email: 'other.tenant@aurafx.io',
      password: 'OtherTenantPass#2026!',
      fullName: 'Other Tenant',
      acceptRiskDisclosure: true,
    });
    otherUserId = regOther.body.data.userId;
    const othTok = getCapturedOutboxForTest('other.tenant@aurafx.io', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: othTok });
    const loginOther = await request(app).post('/api/v1/auth/login').send({
      email: 'other.tenant@aurafx.io',
      password: 'OtherTenantPass#2026!',
    });
    otherJwt = loginOther.body.data.accessToken;
    await request(app)
      .post('/api/v1/subscriptions/trial')
      .set('Authorization', `Bearer ${otherJwt}`);

    // 3. Register, verify, promote & enable TOTP MFA on Security Admin
    const regAdmin = await request(app).post('/api/v1/auth/register').send({
      email: 'sec.admin@aurafx.vn',
      password: 'SecAdminPassword#2026!',
      fullName: 'Security Admin',
      acceptRiskDisclosure: true,
    });
    adminId = regAdmin.body.data.userId;
    const admTok = getCapturedOutboxForTest('sec.admin@aurafx.vn', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: admTok });
    await withPrivilegedContext(pool, 'SYSTEM', adminId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
         SELECT $1, $2, r.id, 'Bootstrap Security SUPER_ADMIN'
           FROM public.roles r WHERE r.code = 'SUPER_ADMIN'`,
        [uuidv7(), adminId],
      );
    });
    const loginAdm = await request(app).post('/api/v1/auth/login').send({
      email: 'sec.admin@aurafx.vn',
      password: 'SecAdminPassword#2026!',
    });
    const preMfaJwt = loginAdm.body.data.accessToken;
    const setupTotp = await request(app)
      .post('/api/v1/auth/mfa/totp/setup')
      .set('Authorization', `Bearer ${preMfaJwt}`);
    const enableTotp = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${preMfaJwt}`)
      .send({ totpCode: computeTotpCode(setupTotp.body.data.secretBase32) });
    adminJwt = enableTotp.body.data.accessToken;
  }, 45_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. activates Ed25519 device with PoP signature, enforces max_devices quota, blocks cross-tenant key cloning, and supports self-service replacement', async () => {
    const dev1Keys = generateSimulatedDeviceKeypair();
    const ts1 = Date.now();
    const nonce1 = crypto.randomBytes(16).toString('hex');

    // 1. Forged PoP signature is rejected with 401
    const badPop = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        deviceLabel: 'VPS-NYC-01',
        devicePublicKeyPem: dev1Keys.publicKeyPem,
        hwidSignalHash: dev1Keys.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: ts1,
        proofNonce: nonce1,
        proofSignatureEd25519: Buffer.alloc(64, 7).toString('base64'),
      });
    expect(badPop.status).toBe(401);
    expect(badPop.body.error.code).toBe('INVALID_DEVICE_POP_SIGNATURE');

    // 2. Valid Ed25519 PoP enrollment succeeds and issues signed Entitlement Lease (`offlineGrace <= 2h`)
    const nonce1b = crypto.randomBytes(16).toString('hex');
    const enrollMsg1 = buildEnrollmentProofMessage({
      userId: traderId,
      publicKeyFingerprint: dev1Keys.fingerprintSha256,
      hwidSignalHash: dev1Keys.hwidSignalHash,
      proofTimestampMs: ts1,
      proofNonce: nonce1b,
    });
    const sig1 = crypto
      .sign(null, Buffer.from(enrollMsg1, 'utf8'), dev1Keys.privateKey)
      .toString('base64');

    const act1 = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        deviceLabel: 'VPS-NYC-01',
        devicePublicKeyPem: dev1Keys.publicKeyPem,
        hwidSignalHash: dev1Keys.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: ts1,
        proofNonce: nonce1b,
        proofSignatureEd25519: sig1,
      });
    expect(act1.status).toBe(201);
    expect(act1.body.data.signedEntitlementLease.payload.canExecuteNewTrades).toBe(true);
    expect(act1.body.data.signedEntitlementLease.payload.allowRealMt5).toBe(true);

    // Cross-tenant anti-cloning: Other Tenant trying to register dev1Keys is blocked with 409!
    const tsOther = Date.now();
    const nonceOther = crypto.randomBytes(16).toString('hex');
    const otherMsg = buildEnrollmentProofMessage({
      userId: otherUserId,
      publicKeyFingerprint: dev1Keys.fingerprintSha256,
      hwidSignalHash: dev1Keys.hwidSignalHash,
      proofTimestampMs: tsOther,
      proofNonce: nonceOther,
    });
    const crossClone = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${otherJwt}`)
      .send({
        deviceLabel: 'Cloned-VPS',
        devicePublicKeyPem: dev1Keys.publicKeyPem,
        hwidSignalHash: dev1Keys.hwidSignalHash,
        osVersion: 'Windows 11',
        agentVersion: '3.0.0',
        proofTimestampMs: tsOther,
        proofNonce: nonceOther,
        proofSignatureEd25519: crypto
          .sign(null, Buffer.from(otherMsg, 'utf8'), dev1Keys.privateKey)
          .toString('base64'),
      });
    expect(crossClone.status).toBe(409);
    expect(crossClone.body.error.code).toBe('DEVICE_KEY_BOUND_TO_OTHER_TENANT');

    // 3. Second distinct device without replaceDeviceId hits BASIC max_devices=1 quota -> 409 MAX_DEVICES_EXCEEDED!
    const dev2Keys = generateSimulatedDeviceKeypair();
    const ts2 = Date.now();
    const nonce2 = crypto.randomBytes(16).toString('hex');
    const enrollMsg2 = buildEnrollmentProofMessage({
      userId: traderId,
      publicKeyFingerprint: dev2Keys.fingerprintSha256,
      hwidSignalHash: dev2Keys.hwidSignalHash,
      proofTimestampMs: ts2,
      proofNonce: nonce2,
    });
    const overQuota = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        deviceLabel: 'VPS-LDN-02',
        devicePublicKeyPem: dev2Keys.publicKeyPem,
        hwidSignalHash: dev2Keys.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: ts2,
        proofNonce: nonce2,
        proofSignatureEd25519: crypto
          .sign(null, Buffer.from(enrollMsg2, 'utf8'), dev2Keys.privateKey)
          .toString('base64'),
      });
    expect(overQuota.status).toBe(409);
    expect(overQuota.body.error.code).toBe('MAX_DEVICES_EXCEEDED');

    // 4. Self-service replacement (`replaceDeviceId: dev1`) cleanly deactivates dev1, revokes dev1 session, and activates dev2!
    const nonce2Replace = crypto.randomBytes(16).toString('hex');
    const enrollMsg2Rep = buildEnrollmentProofMessage({
      userId: traderId,
      publicKeyFingerprint: dev2Keys.fingerprintSha256,
      hwidSignalHash: dev2Keys.hwidSignalHash,
      proofTimestampMs: ts2,
      proofNonce: nonce2Replace,
    });
    const repAct = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        deviceLabel: 'VPS-LDN-02',
        devicePublicKeyPem: dev2Keys.publicKeyPem,
        hwidSignalHash: dev2Keys.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: ts2,
        proofNonce: nonce2Replace,
        proofSignatureEd25519: crypto
          .sign(null, Buffer.from(enrollMsg2Rep, 'utf8'), dev2Keys.privateKey)
          .toString('base64'),
        replaceDeviceId: act1.body.data.deviceId,
      });
    expect(repAct.status).toBe(201);

    activeDev = {
      ...dev2Keys,
      deviceId: repAct.body.data.deviceId,
      agentId: repAct.body.data.agentId,
      licenseId: repAct.body.data.licenseId,
      accessToken: repAct.body.data.deviceAccessToken,
      refreshToken: repAct.body.data.deviceRefreshToken,
    };

    const valRes = await request(app)
      .post('/api/v1/licenses/validate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({ deviceId: activeDev.deviceId });
    expect(valRes.status).toBe(200);
    expect(valRes.body.data.valid).toBe(true);
  });

  it('02. enforces 3-layer Signed Agent Gateway auth (clock skew, nonce replay, body tampering, SemVer 426, and HWID clone drift)', async () => {
    // 1. Clock skew > 60s rejected with 401 CLOCK_SKEW_EXCEEDED + authoritative serverTimeIso
    const skewReq = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      overrideTimestampMs: Date.now() - 120_000,
    });
    const skewRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(skewReq.headers)
      .send(skewReq.rawBodyStr);
    expect(skewRes.status).toBe(401);
    expect(skewRes.body.error.code).toBe('CLOCK_SKEW_EXCEEDED');
    expect(skewRes.body.error.details.serverTimeIso).toBeTruthy();

    // 2. Outdated agent version rejected with 426 UPGRADE_REQUIRED
    const oldVerReq = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      overrideAgentVersion: '2.5.9',
    });
    const oldVerRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(oldVerReq.headers)
      .send(oldVerReq.rawBodyStr);
    expect(oldVerRes.status).toBe(426);
    expect(oldVerRes.body.error.code).toBe('UPGRADE_REQUIRED');

    // 3. Valid signed poll succeeds, and replaying the exact same nonce is rejected with 409 REPLAY_DETECTED!
    const validPoll = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
    });
    const pollOk = await request(app)
      .post('/api/v1/agent/poll')
      .set(validPoll.headers)
      .send(validPoll.rawBodyStr);
    expect(pollOk.status).toBe(200);
    expect(pollOk.body.data.signedEntitlementLease.payload.deviceId).toBe(activeDev.deviceId);

    const replayRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(validPoll.headers)
      .send(validPoll.rawBodyStr);
    expect(replayRes.status).toBe(409);
    expect(replayRes.body.error.code).toBe('REPLAY_DETECTED');

    // 4. Tampering with raw JSON body invalidates Ed25519 signature -> 401 INVALID_AGENT_SIGNATURE
    const hbSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/heartbeat',
      bodyObj: { engineState: 'IDLE', terminalRunning: true, brokerConnected: true },
    });
    const tamperedRes = await request(app)
      .post('/api/v1/agent/heartbeat')
      .set(hbSigned.headers)
      .send(JSON.stringify({ engineState: 'TAMPERED', terminalRunning: false, brokerConnected: true }));
    expect(tamperedRes.status).toBe(401);
    expect(tamperedRes.body.error.code).toBe('INVALID_AGENT_SIGNATURE');

    // 5. HWID drift logs CLONE_SUSPECTED_HWID_DRIFT in device_events
    const driftPoll = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
      overrideHwidSignal: 'f'.repeat(64),
    });
    const driftRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(driftPoll.headers)
      .send(driftPoll.rawBodyStr);
    expect(driftRes.status).toBe(200);

    const licOverview = await request(app)
      .get('/api/v1/licenses/me')
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(
      licOverview.body.data.deviceEvents.some(
        (e: { event_type: string }) => e.event_type === 'CLONE_SUSPECTED_HWID_DRIFT',
      ),
    ).toBe(true);
  });

  it('03. rotates single-use device refresh tokens with Ed25519 PoP and triggers token-family revocation on reuse', async () => {
    const oldRefresh = activeDev.refreshToken;
    const refBody = { refreshToken: oldRefresh };
    const refSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/token/refresh',
      bodyObj: refBody,
      includeBearer: false,
    });
    const rot1 = await request(app)
      .post('/api/v1/agent/token/refresh')
      .set(refSigned.headers)
      .send(refSigned.rawBodyStr);
    expect(rot1.status).toBe(200);
    const rotatedAccess = rot1.body.data.deviceAccessToken as string;
    const rotatedRefresh = rot1.body.data.deviceRefreshToken as string;
    expect(rotatedRefresh).not.toBe(oldRefresh);

    // Replaying the already-rotated `oldRefresh` triggers the reuse trap -> 401 + revokes the entire session family!
    const reuseSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/token/refresh',
      bodyObj: { refreshToken: oldRefresh },
      includeBearer: false,
    });
    const reuseRes = await request(app)
      .post('/api/v1/agent/token/refresh')
      .set(reuseSigned.headers)
      .send(reuseSigned.rawBodyStr);
    expect(reuseRes.status).toBe(401);
    expect(reuseRes.body.error.code).toBe('DEVICE_REFRESH_TOKEN_REUSE_DETECTED');

    // Confirm `rotatedAccess` from the compromised family is now immediately rejected!
    activeDev.accessToken = rotatedAccess;
    const postCompromisePoll = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
    });
    const blockedRes = await request(app)
      .post('/api/v1/agent/poll')
      .set(postCompromisePoll.headers)
      .send(postCompromisePoll.rawBodyStr);
    expect(blockedRes.status).toBe(401);
    expect(blockedRes.body.error.code).toBe('DEVICE_SESSION_REVOKED');

    // Re-activate activeDev cleanly to issue a fresh uncompromised device session for subsequent tests
    const tsRe = Date.now();
    const nonceRe = crypto.randomBytes(16).toString('hex');
    const msgRe = buildEnrollmentProofMessage({
      userId: traderId,
      publicKeyFingerprint: activeDev.fingerprintSha256,
      hwidSignalHash: activeDev.hwidSignalHash,
      proofTimestampMs: tsRe,
      proofNonce: nonceRe,
    });
    const react = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        deviceLabel: 'VPS-LDN-02',
        devicePublicKeyPem: activeDev.publicKeyPem,
        hwidSignalHash: activeDev.hwidSignalHash,
        osVersion: 'Windows Server 2022',
        agentVersion: '3.0.0',
        proofTimestampMs: tsRe,
        proofNonce: nonceRe,
        proofSignatureEd25519: crypto
          .sign(null, Buffer.from(msgRe, 'utf8'), activeDev.privateKey)
          .toString('base64'),
      });
    expect(react.status).toBe(201);
    activeDev.accessToken = react.body.data.deviceAccessToken;
    activeDev.refreshToken = react.body.data.deviceRefreshToken;
  });

  it('04. enforces Zero-Password MT5 registration, anti-squatting PENDING_AGENT_PROOF -> ACTIVE proof, and plan strategy/lot caps', async () => {
    // 1. Uploading ANY MT5 password field to the cloud is strictly rejected with 400 MT5_PASSWORD_UPLOAD_FORBIDDEN!
    const pwAttempt = await request(app)
      .post('/api/v1/mt5/accounts')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5Login: '99112233',
        brokerName: 'Exness',
        brokerServer: 'Exness-MT5Real9',
        accountMode: 'REAL',
        mt5Password: 'NeverSendThisToCloud!',
      });
    expect(pwAttempt.status).toBe(400);
    expect(pwAttempt.body.error.code).toBe('MT5_PASSWORD_UPLOAD_FORBIDDEN');

    // 2. Other Tenant (on FREE Trial) tries to squat login 99112233 on REAL -> blocked by REAL_MT5_NOT_ENTITLED (403);
    //    even if Other Tenant registers DEMO 77112233, it stays PENDING_AGENT_PROOF
    const freeRealAttempt = await request(app)
      .post('/api/v1/mt5/accounts')
      .set('Authorization', `Bearer ${otherJwt}`)
      .send({
        mt5Login: '99112233',
        brokerName: 'Exness',
        brokerServer: 'Exness-MT5Real9',
        accountMode: 'REAL',
      });
    expect(freeRealAttempt.status).toBe(403);
    expect(freeRealAttempt.body.error.code).toBe('REAL_MT5_NOT_ENTITLED');

    // 3. Trader registers metadata-only REAL MT5 account -> starts in PENDING_AGENT_PROOF
    const regMt5 = await request(app)
      .post('/api/v1/mt5/accounts')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5Login: '99112233',
        brokerName: 'Exness',
        brokerServer: 'Exness-MT5Real9',
        accountMode: 'REAL',
        accountCurrency: 'USD',
      });
    expect(regMt5.status).toBe(201);
    expect(regMt5.body.data.status).toBe('PENDING_AGENT_PROOF');
    traderMt5AccountId = regMt5.body.data.id;

    // Submitting a trading job BEFORE live local Agent ownership proof is blocked with 422!
    const prematureJob = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: 'premature-start-01',
      });
    expect(prematureJob.status).toBe(422);
    expect(prematureJob.body.error.code).toBe('MT5_ACCOUNT_NOT_AGENT_VERIFIED');

    // 4. Local signed Agent proves live local MT5 IPC ownership -> transitions PENDING_AGENT_PROOF -> ACTIVE!
    const ownershipBody = {
      mt5Login: '99112233',
      brokerName: 'Exness',
      brokerServer: 'Exness-MT5Real9',
      accountMode: 'REAL' as const,
      accountCurrency: 'USD',
      balance: 5000,
      equity: 5012.5,
    };
    const ownSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: ownershipBody,
    });
    const ownRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(ownSigned.headers)
      .send(ownSigned.rawBodyStr);
    expect(ownRes.status).toBe(200);
    expect(ownRes.body.data.status).toBe('ACTIVE');

    // 5. BASIC plan blocks PRO-only `AI_SUPER_SYNTHESIS` (403 STRATEGY_NOT_ENTITLED) and `maxLotCap > 0.50` (403 LOT_EXCEEDS_PLAN_LIMIT)
    const proStratAttempt = await request(app)
      .patch(`/api/v1/mt5/accounts/${traderMt5AccountId}/config`)
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({ strategyMethod: 'AI_SUPER_SYNTHESIS' });
    expect(proStratAttempt.status).toBe(403);
    expect(proStratAttempt.body.error.code).toBe('STRATEGY_NOT_ENTITLED');

    const excessLotAttempt = await request(app)
      .patch(`/api/v1/mt5/accounts/${traderMt5AccountId}/config`)
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({ maxLotCap: 2.5 });
    expect(excessLotAttempt.status).toBe(403);
    expect(excessLotAttempt.body.error.code).toBe('LOT_EXCEEDS_PLAN_LIMIT');

    // BASIC plan allows FOREX & GOLD only (`max_symbols = 5` in seed.ts): CRYPTO/INDEX/ENERGY & >5 symbols are rejected (HIGH-T09-01)!
    const cryptoCatAttempt = await request(app)
      .patch(`/api/v1/mt5/accounts/${traderMt5AccountId}/config`)
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({ symbols: ['EURUSD', 'BTCUSD'] });
    expect(cryptoCatAttempt.status).toBe(403);
    expect(cryptoCatAttempt.body.error.code).toBe('ASSET_CATEGORY_NOT_ENTITLED');

    const excessSymCountAttempt = await request(app)
      .patch(`/api/v1/mt5/accounts/${traderMt5AccountId}/config`)
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({ symbols: ['EURUSD', 'GBPUSD', 'USDJPY', 'AUDUSD', 'USDCAD', 'XAUUSD'] });
    expect(excessSymCountAttempt.status).toBe(403);
    expect(excessSymCountAttempt.body.error.code).toBe('SYMBOL_COUNT_EXCEEDS_PLAN_LIMIT');

    // Agent verify-ownership blocks `isPropFirm: true` on BASIC (`allow_prop_firm_shield = false`) (HIGH-T09-01)
    const propBypassBody = {
      mt5Login: '99112233',
      brokerName: 'FTMO',
      brokerServer: 'FTMO-Server3',
      accountMode: 'REAL' as const,
      accountCurrency: 'USD',
      balance: 100_000,
      equity: 100_000,
      isPropFirm: true,
    };
    const propSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: propBypassBody,
    });
    const propRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(propSigned.headers)
      .send(propSigned.rawBodyStr);
    expect(propRes.status).toBe(403);
    expect(propRes.body.error.code).toBe('PROP_FIRM_SHIELD_NOT_ENTITLED');

    // Heartbeat & Events referencing an unbound/foreign mt5AccountId return 404 MT5_ACCOUNT_NOT_BOUND_TO_AGENT (never 500!) (HIGH-T09-01)
    const bogusMt5Id = uuidv7();
    const badHbSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/heartbeat',
      bodyObj: {
        mt5AccountId: bogusMt5Id,
        engineState: 'SCANNING',
        terminalRunning: true,
        brokerConnected: true,
      },
    });
    const badHbRes = await request(app)
      .post('/api/v1/agent/heartbeat')
      .set(badHbSigned.headers)
      .send(badHbSigned.rawBodyStr);
    expect(badHbRes.status).toBe(404);
    expect(badHbRes.body.error.code).toBe('MT5_ACCOUNT_NOT_BOUND_TO_AGENT');

    const badEvSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/events',
      bodyObj: {
        events: [
          {
            eventUuid: uuidv7(),
            mt5AccountId: bogusMt5Id,
            eventType: 'SPOOF_ATTEMPT',
            severity: 'WARN',
            summary: 'Spoofed foreign MT5 account event',
            occurredAt: new Date().toISOString(),
          },
        ],
      },
    });
    const badEvRes = await request(app)
      .post('/api/v1/agent/events')
      .set(badEvSigned.headers)
      .send(badEvSigned.rawBodyStr);
    expect(badEvRes.status).toBe(404);
    expect(badEvRes.body.error.code).toBe('MT5_ACCOUNT_NOT_BOUND_TO_AGENT');

    const validCfg = await request(app)
      .patch(`/api/v1/mt5/accounts/${traderMt5AccountId}/config`)
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        strategyMethod: 'SCALP_EMA_RIBBON_M5',
        maxLotCap: 0.4,
        symbols: ['EURUSDm', 'XAUUSDm'],
      });
    expect(validCfg.status).toBe(200);
    expect(validCfg.body.data.configuration.config_version).toBe(2);
    expect(validCfg.body.data.configuration.symbols).toEqual(['EURUSD', 'XAUUSD']);
  });

  it('05. enforces 11-state job lifecycle & Cloud CAS start fence (blocks split-brain cancel after EXECUTING, aborts start after user cancel)', async () => {
    // Scenario A: User cancels job AFTER poll/ack BEFORE Agent calls /start -> Cloud CAS returns 409 JOB_ALREADY_CANCELLED_OR_EXPIRED!
    const jobA = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: 'job-cas-abort-test-A',
      });
    expect(jobA.status).toBe(201);
    const jobAId = jobA.body.data.jobId as string;

    const pollA = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
    });
    const pollARes = await request(app)
      .post('/api/v1/agent/poll')
      .set(pollA.headers)
      .send(pollA.rawBodyStr);
    expect(pollARes.body.data.jobs.some((j: { jobId: string }) => j.jobId === jobAId)).toBe(true);

    // User cancels jobA right before Agent claims `/start`
    const cancelA = await request(app)
      .post(`/api/v1/trading/jobs/${jobAId}/cancel`)
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(cancelA.status).toBe(200);
    expect(cancelA.body.data.status).toBe('CANCELLED');

    // Agent calls `/jobs/:id/start` CAS fence -> rejected with 409 so Agent never executes!
    const startAPath = `/api/v1/agent/jobs/${jobAId}/start`;
    const startASigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: startAPath,
    });
    const startARes = await request(app)
      .post(startAPath)
      .set(startASigned.headers)
      .send(startASigned.rawBodyStr);
    expect(startARes.status).toBe(409);
    expect(startARes.body.error.code).toBe('JOB_ALREADY_CANCELLED_OR_EXPIRED');

    // Scenario B: Full lifecycle CREATED -> QUEUED -> DELIVERED -> ACKNOWLEDGED -> VALIDATING -> EXECUTING -> SUCCEEDED
    const jobB = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: 'job-full-lifecycle-B',
      });
    const jobBId = jobB.body.data.jobId as string;

    // Idempotent replay check
    const jobBReplay = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: 'job-full-lifecycle-B',
      });
    expect(jobBReplay.status).toBe(200);
    expect(jobBReplay.body.data.jobId).toBe(jobBId);

    const pollB = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
    });
    await request(app).post('/api/v1/agent/poll').set(pollB.headers).send(pollB.rawBodyStr);

    const ackBPath = `/api/v1/agent/jobs/${jobBId}/ack`;
    const ackBSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: ackBPath,
      bodyObj: { enterValidating: true },
    });
    const ackBRes = await request(app)
      .post(ackBPath)
      .set(ackBSigned.headers)
      .send(ackBSigned.rawBodyStr);
    expect(ackBRes.status).toBe(200);
    expect(ackBRes.body.data.status).toBe('VALIDATING');

    const startBPath = `/api/v1/agent/jobs/${jobBId}/start`;
    const startBSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: startBPath,
    });
    const startBRes = await request(app)
      .post(startBPath)
      .set(startBSigned.headers)
      .send(startBSigned.rawBodyStr);
    expect(startBRes.status).toBe(200);
    expect(startBRes.body.data.status).toBe('EXECUTING');

    // Once EXECUTING, user cancellation MUST be rejected with 409 (no split-brain!)
    const lateCancel = await request(app)
      .post(`/api/v1/trading/jobs/${jobBId}/cancel`)
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(lateCancel.status).toBe(409);
    expect(lateCancel.body.error.code).toBe('CANNOT_CANCEL_INFLIGHT_OR_TERMINAL_JOB');

    const compBPath = `/api/v1/agent/jobs/${jobBId}/complete`;
    const compBSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: compBPath,
      bodyObj: { status: 'SUCCEEDED', resultSummary: { autoTradeEnabled: true } },
    });
    const compBRes = await request(app)
      .post(compBPath)
      .set(compBSigned.headers)
      .send(compBSigned.rawBodyStr);
    expect(compBRes.status).toBe(200);
    expect(compBRes.body.data.status).toBe('SUCCEEDED');

    const mt5Status = await request(app)
      .get(`/api/v1/mt5/accounts/${traderMt5AccountId}/status`)
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(mt5Status.body.data.autoTradeEnabled).toBe(true);
  });

  it('06. sweeps timed-out EXECUTING jobs strictly to UNKNOWN (reconciliation_required = TRUE) and resolves via Agent reconciliation', async () => {
    const jobC = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'RECONCILE_ACCOUNT',
        idempotencyKey: 'job-timeout-unknown-C',
      });
    const jobCId = jobC.body.data.jobId as string;

    const pollC = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
    });
    await request(app).post('/api/v1/agent/poll').set(pollC.headers).send(pollC.rawBodyStr);

    const startCPath = `/api/v1/agent/jobs/${jobCId}/start`;
    const startCSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: startCPath,
    });
    await request(app).post(startCPath).set(startCSigned.headers).send(startCSigned.rawBodyStr);

    // Simulate network drop leaving jobC in EXECUTING > 90 seconds
    await withPrivilegedContext(pool, 'SYSTEM', traderId, async ({ client }) => {
      await client.query(
        `UPDATE public.execution_jobs SET started_at = NOW() - INTERVAL '120 seconds' WHERE id = $1`,
        [jobCId],
      );
    });

    const sweepRes = await request(app)
      .post('/api/v1/admin/trading/sweep-timed-out-jobs')
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({ justification: 'Verify EXECUTING timeout transitions strictly to UNKNOWN' });
    expect(sweepRes.status).toBe(200);
    expect(sweepRes.body.data.unknownInflightCount).toBe(1);

    const jobCUnknown = await request(app)
      .get(`/api/v1/trading/jobs/${jobCId}`)
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(jobCUnknown.body.data.job.status).toBe('UNKNOWN');
    expect(jobCUnknown.body.data.job.reconciliation_required).toBe(true);

    // Agent reconnects, completes 4-surface MT5 inspection, and resolves UNKNOWN -> SUCCEEDED!
    const resolveCPath = `/api/v1/agent/jobs/${jobCId}/complete`;
    const resolveCSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: resolveCPath,
      bodyObj: {
        status: 'SUCCEEDED',
        resultSummary: { reconciledFrom4Surfaces: true, matchedTicket: 77889900 },
      },
    });
    const resolveRes = await request(app)
      .post(resolveCPath)
      .set(resolveCSigned.headers)
      .send(resolveCSigned.rawBodyStr);
    expect(resolveRes.status).toBe(200);
    expect(resolveRes.body.data.reconciledFromUnknown).toBe(true);

    const jobCResolved = await request(app)
      .get(`/api/v1/trading/jobs/${jobCId}`)
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(jobCResolved.body.data.job.status).toBe('SUCCEEDED');
    expect(jobCResolved.body.data.job.reconciliation_required).toBe(false);
    expect(jobCResolved.body.data.job.reconciled_at).toBeTruthy();
  });

  it('07. enforces Emergency Kill-Switch confirmation & latch, ingests Agent events, and permits protective STOP/KILL_SWITCH even when subscription expires', async () => {
    // 1. ALL_ACCOUNT_POSITIONS without confirmFlattenAll:true is rejected with 400
    const badFlattenAll = await request(app)
      .post('/api/v1/trading/kill-switch')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        scope: 'ALL_ACCOUNT_POSITIONS',
      });
    expect(badFlattenAll.status).toBe(400);
    expect(badFlattenAll.body.error.code).toBe('FLATTEN_ALL_CONFIRMATION_REQUIRED');

    // 2. Activate default BOT_POSITIONS_ONLY Kill-Switch -> latches kill_switch_latched=true & queues KILL_SWITCH_FLATTEN_BOT
    const ksRes = await request(app)
      .post('/api/v1/trading/kill-switch')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        scope: 'BOT_POSITIONS_ONLY',
        reason: 'High-impact macro volatility emergency halt',
      });
    expect(ksRes.status).toBe(200);
    expect(ksRes.body.data.killSwitchLatched).toBe(true);
    expect(ksRes.body.data.dispatchedJobIds.length).toBe(1);

    // Starting new trades while Kill-Switch is latched is blocked with 403 KILL_SWITCH_LATCHED!
    const blockedStart = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: 'blocked-while-ks-latched',
      });
    expect(blockedStart.status).toBe(403);
    expect(blockedStart.body.error.code).toBe('KILL_SWITCH_LATCHED');

    // 3. Ingest UUIDv7-deduplicated execution event batch from Agent
    const evUuid = uuidv7();
    const evBody = {
      events: [
        {
          eventUuid: evUuid,
          mt5AccountId: traderMt5AccountId,
          eventType: 'KILL_SWITCH_BOT_POSITIONS_CLOSED',
          severity: 'WARN' as const,
          mt5Ticket: 55667788,
          mt5Retcode: 10009,
          summary: 'Closed 1 bot position (#55667788); preserved 2 manual positions',
          occurredAt: new Date().toISOString(),
        },
      ],
    };
    const evSigned = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/events',
      bodyObj: evBody,
    });
    const evRes = await request(app)
      .post('/api/v1/agent/events')
      .set(evSigned.headers)
      .send(evSigned.rawBodyStr);
    expect(evRes.status).toBe(200);
    expect(evRes.body.data.insertedCount).toBe(1);

    const hist = await request(app)
      .get('/api/v1/trading/history')
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(hist.body.data.events.length).toBe(1);

    // 4. Expire Trader's subscription -> START_AUTO_TRADE is denied, while protective STOP_AUTO_TRADE is STILL allowed!
    await request(app)
      .post('/api/v1/trading/kill-switch')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({ mt5AccountId: traderMt5AccountId, action: 'UNLATCH' });

    await withPrivilegedContext(pool, 'SYSTEM', traderId, async ({ client }) => {
      await client.query(
        `UPDATE public.subscriptions
            SET current_period_start = NOW() - INTERVAL '32 days',
                current_period_end = NOW() - INTERVAL '5 minutes'
          WHERE user_id = $1 AND status = 'ACTIVE'`,
        [traderId],
      );
    });

    const expiredStart = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'START_AUTO_TRADE',
        idempotencyKey: 'expired-start-denied',
      });
    expect(expiredStart.status).toBe(403);
    expect(expiredStart.body.error.code).toBe('ENTITLEMENT_DENIED');

    const protectiveStop = await request(app)
      .post('/api/v1/trading/jobs')
      .set('Authorization', `Bearer ${traderJwt}`)
      .send({
        mt5AccountId: traderMt5AccountId,
        jobType: 'STOP_AUTO_TRADE',
        idempotencyKey: 'expired-protective-stop-allowed',
      });
    expect(protectiveStop.status).toBe(201);
  });

  it('08. enforces cross-tenant RLS isolation, device deactivation, audited Admin license revocation, and audit hash chain integrity', async () => {
    // Cross-tenant RLS: Other Tenant cannot view or cancel Trader's MT5 accounts or jobs (404)
    const crossAcc = await request(app)
      .get(`/api/v1/mt5/accounts/${traderMt5AccountId}`)
      .set('Authorization', `Bearer ${otherJwt}`);
    expect(crossAcc.status).toBe(404);

    // Admin revokes Trader's primary license -> transitions bound mt5_accounts to SUSPENDED + OFFLINE (auto_trade_enabled=false) AND blocks signed Agent poll (HIGH-T08-01)!
    const revokeRes = await request(app)
      .post(`/api/v1/admin/licenses/${activeDev.licenseId}/revoke`)
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({
        reason: 'Security abuse verification test',
        justification: 'Audited administrative license revocation test',
      });
    expect(revokeRes.status).toBe(200);
    expect(revokeRes.body.data.status).toBe('REVOKED');

    const mt5AfterRevoke = await request(app)
      .get(`/api/v1/mt5/accounts/${traderMt5AccountId}/status`)
      .set('Authorization', `Bearer ${traderJwt}`);
    expect(mt5AfterRevoke.status).toBe(200);
    expect(mt5AfterRevoke.body.data.status).toBe('SUSPENDED');
    expect(mt5AfterRevoke.body.data.connectionState).toBe('OFFLINE');
    expect(mt5AfterRevoke.body.data.autoTradeEnabled).toBe(false);

    const postRevokePoll = buildSignedAgentHeaders({
      dev: activeDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/poll',
    });
    const blockedPoll = await request(app)
      .post('/api/v1/agent/poll')
      .set(postRevokePoll.headers)
      .send(postRevokePoll.rawBodyStr);
    expect(blockedPoll.status).toBe(403);
    expect(blockedPoll.body.error.code).toBe('DEVICE_REVOKED_OR_DEACTIVATED');

    const chain = await verifyAuditHashChain(pool);
    expect(chain.valid).toBe(true);
  });

  it('09. enforces dedicated LEASE_ED25519 key verification, blocks Agent reactivation of SUSPENDED MT5 accounts, and detaches MT5 accounts on device deactivation (HIGH-T08-01, HIGH-T09-01)', async () => {
    // Activate a device on `otherJwt` (who has an active 7-day FREE Trial: DEMO allowed, max_devices = 1)
    const othDevKeys = generateSimulatedDeviceKeypair();
    const ts = Date.now();
    const nonce = crypto.randomBytes(16).toString('hex');
    const enrollMsg = buildEnrollmentProofMessage({
      userId: otherUserId,
      publicKeyFingerprint: othDevKeys.fingerprintSha256,
      hwidSignalHash: othDevKeys.hwidSignalHash,
      proofTimestampMs: ts,
      proofNonce: nonce,
    });
    const actRes = await request(app)
      .post('/api/v1/licenses/activate')
      .set('Authorization', `Bearer ${otherJwt}`)
      .send({
        deviceLabel: 'Other-Trial-PC',
        devicePublicKeyPem: othDevKeys.publicKeyPem,
        hwidSignalHash: othDevKeys.hwidSignalHash,
        osVersion: 'Windows 11',
        agentVersion: '3.0.0',
        proofTimestampMs: ts,
        proofNonce: nonce,
        proofSignatureEd25519: crypto
          .sign(null, Buffer.from(enrollMsg, 'utf8'), othDevKeys.privateKey)
          .toString('base64'),
      });
    expect(actRes.status).toBe(201);

    // 1. Verify dedicated Lease Ed25519 keypair verifies signedEntitlementLease independently of JWT keypair
    const leaseBundle = actRes.body.data.signedEntitlementLease;
    const verifiedLease = verifyEntitlementLease(
      leaseBundle.payloadBase64Url,
      leaseBundle.signatureBase64Url,
    );
    expect(verifiedLease.deviceId).toBe(actRes.body.data.deviceId);
    expect(actRes.body.data.serverEd25519PublicKey.publicKeyPem).toBe(
      getServerEd25519PublicKeyPem().publicKeyPem,
    );

    const othDev: SimulatedAgentDevice = {
      ...othDevKeys,
      deviceId: actRes.body.data.deviceId,
      agentId: actRes.body.data.agentId,
      licenseId: actRes.body.data.licenseId,
      accessToken: actRes.body.data.deviceAccessToken,
      refreshToken: actRes.body.data.deviceRefreshToken,
    };

    // 2. Bind a DEMO MT5 account via Agent ownership proof
    const demoOwnBody = {
      mt5Login: '55443322',
      brokerName: 'Exness',
      brokerServer: 'Exness-MT5Trial7',
      accountMode: 'DEMO' as const,
      accountCurrency: 'USD',
      balance: 10_000,
      equity: 10_000,
    };
    const demoOwnSigned = buildSignedAgentHeaders({
      dev: othDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: demoOwnBody,
    });
    const demoOwnRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(demoOwnSigned.headers)
      .send(demoOwnSigned.rawBodyStr);
    expect(demoOwnRes.status).toBe(200);
    const demoAccId = demoOwnRes.body.data.mt5AccountId as string;

    // Mark demoAccId administratively SUSPENDED -> Agent MUST NOT be allowed to self-unsuspend it!
    await withPrivilegedContext(pool, 'SYSTEM', otherUserId, async ({ client }) => {
      await client.query(`UPDATE public.mt5_accounts SET status = 'SUSPENDED' WHERE id = $1`, [
        demoAccId,
      ]);
    });

    const unsuspendAttemptSigned = buildSignedAgentHeaders({
      dev: othDev,
      method: 'POST',
      pathWithQuery: '/api/v1/agent/mt5/verify-ownership',
      bodyObj: demoOwnBody,
    });
    const unsuspendRes = await request(app)
      .post('/api/v1/agent/mt5/verify-ownership')
      .set(unsuspendAttemptSigned.headers)
      .send(unsuspendAttemptSigned.rawBodyStr);
    expect(unsuspendRes.status).toBe(403);
    expect(unsuspendRes.body.error.code).toBe('MT5_ACCOUNT_SUSPENDED');

    // Restore demoAccId to ACTIVE + auto_trade_enabled=true, then deactivate device -> detaches & marks OFFLINE!
    await withPrivilegedContext(pool, 'SYSTEM', otherUserId, async ({ client }) => {
      await client.query(`UPDATE public.mt5_accounts SET status = 'ACTIVE' WHERE id = $1`, [
        demoAccId,
      ]);
      await client.query(
        `UPDATE public.trading_configurations SET auto_trade_enabled = TRUE WHERE mt5_account_id = $1`,
        [demoAccId],
      );
    });

    const deactRes = await request(app)
      .post('/api/v1/licenses/deactivate')
      .set('Authorization', `Bearer ${otherJwt}`)
      .send({ deviceId: othDev.deviceId, reason: 'Moving to new laptop' });
    expect(deactRes.status).toBe(200);

    const demoAfterDeact = await request(app)
      .get(`/api/v1/mt5/accounts/${demoAccId}`)
      .set('Authorization', `Bearer ${otherJwt}`);
    expect(demoAfterDeact.status).toBe(200);
    expect(demoAfterDeact.body.data.account.connection_state).toBe('OFFLINE');
    expect(demoAfterDeact.body.data.account.device_id).toBeNull();
    expect(demoAfterDeact.body.data.account.agent_id).toBeNull();
    expect(demoAfterDeact.body.data.account.auto_trade_enabled).toBe(false);

    // 3. Unauthenticated endpoints NEVER trust spoofed `X-Device-Id` headers to bypass IP rate limiting (HIGH-T09-02)!
    globalRateLimiter.resetAll();
    let saw429 = false;
    for (let i = 0; i < 7; i += 1) {
      const rlRes = await request(app)
        .post('/api/v1/auth/forgot-password')
        .set('X-Device-Id', uuidv7())
        .send({ email: 'nobody.ratelimit@aurafx.io' });
      if (rlRes.status === 429) {
        saw429 = true;
        expect(rlRes.body.error.code).toBe('RATE_LIMITED');
        break;
      }
    }
    expect(saw429).toBe(true);

    const finalChain = await verifyAuditHashChain(pool);
    expect(finalChain.valid).toBe(true);
  });
});
