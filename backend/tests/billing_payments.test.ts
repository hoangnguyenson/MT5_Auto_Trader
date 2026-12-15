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
import { buildSignedTimestampedHmacHeader } from '../src/modules/payments/adapters.ts';
import { computeTotpCode } from '../src/security/crypto.ts';

function buildSignedVnpayPayload(params: Record<string, string>, secret: string): string {
  const sortedKeys = Object.keys(params)
    .filter((k) => k.startsWith('vnp_'))
    .sort();
  const query = new URLSearchParams();
  for (const k of sortedKeys) {
    query.append(k, params[k]!);
  }
  const vnp_SecureHash = crypto
    .createHmac('sha512', secret)
    .update(query.toString(), 'utf8')
    .digest('hex');
  return JSON.stringify({ ...params, vnp_SecureHash });
}

describe('TASKS 06 & 07 — Subscriptions, Entitlements, 15% Affiliate Time & Payment Webhooks', () => {
  let pool: pg.Pool;
  let app: Express;

  let aliceId = '';
  let aliceJwt = '';
  let aliceRefCode = '';

  let bobId = '';
  let bobJwt = '';
  let bobPrimaryLicenseCode = '';
  let bobVnpayOrderNumber = '';
  let bobVnpayTxId = '';
  let bobStripeTxId = '';

  let adminId = '';
  let adminJwt = '';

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

    // Register & verify Alice (Referrer, VN/VND)
    const regAlice = await request(app).post('/api/v1/auth/register').send({
      email: 'alice.referrer@aurafx.vn',
      password: 'AlicePassword#2026!',
      fullName: 'Alice Referrer',
      countryCode: 'VN',
      preferredCurrency: 'VND',
      acceptRiskDisclosure: true,
    });
    aliceId = regAlice.body.data.userId;
    const aliceTok = getCapturedOutboxForTest('alice.referrer@aurafx.vn', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: aliceTok });
    const loginAlice = await request(app).post('/api/v1/auth/login').send({
      email: 'alice.referrer@aurafx.vn',
      password: 'AlicePassword#2026!',
    });
    aliceJwt = loginAlice.body.data.accessToken;
    aliceRefCode = loginAlice.body.data.user.referralCode;

    // Register & verify Bob (Referred by Alice)
    const regBob = await request(app).post('/api/v1/auth/register').send({
      email: 'bob.buyer@aurafx.io',
      password: 'BobBuyerPassword#2026!',
      fullName: 'Bob Buyer',
      countryCode: 'VN',
      preferredCurrency: 'VND',
      referralCode: aliceRefCode,
      acceptRiskDisclosure: true,
    });
    bobId = regBob.body.data.userId;
    const bobTok = getCapturedOutboxForTest('bob.buyer@aurafx.io', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: bobTok });
    const loginBob = await request(app).post('/api/v1/auth/login').send({
      email: 'bob.buyer@aurafx.io',
      password: 'BobBuyerPassword#2026!',
    });
    bobJwt = loginBob.body.data.accessToken;

    // Register, verify, grant SUPER_ADMIN & enable TOTP MFA on Finance Admin
    const regAdmin = await request(app).post('/api/v1/auth/register').send({
      email: 'finance.admin@aurafx.vn',
      password: 'FinanceAdminPass#2026!',
      fullName: 'Finance Super Admin',
      acceptRiskDisclosure: true,
    });
    adminId = regAdmin.body.data.userId;
    const admTok = getCapturedOutboxForTest('finance.admin@aurafx.vn', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: admTok });
    await withPrivilegedContext(pool, 'SYSTEM', adminId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
         SELECT $1, $2, r.id, 'Bootstrap Finance SUPER_ADMIN'
           FROM public.roles r WHERE r.code = 'SUPER_ADMIN'`,
        [uuidv7(), adminId],
      );
    });
    const loginAdm = await request(app).post('/api/v1/auth/login').send({
      email: 'finance.admin@aurafx.vn',
      password: 'FinanceAdminPass#2026!',
    });
    const preMfaJwt = loginAdm.body.data.accessToken;
    const totpSetup = await request(app)
      .post('/api/v1/auth/mfa/totp/setup')
      .set('Authorization', `Bearer ${preMfaJwt}`);
    const totpEnable = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${preMfaJwt}`)
      .send({ totpCode: computeTotpCode(totpSetup.body.data.secretBase32) });
    adminJwt = totpEnable.body.data.accessToken;
  }, 45_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. exposes dual-currency VND/USD integer minor-unit catalog and honest provider capabilities', async () => {
    const res = await request(app).get('/api/v1/plans');
    expect(res.status).toBe(200);
    expect(res.body.data.plans.length).toBe(3);

    const pro = res.body.data.plans.find((p: { code: string }) => p.code === 'PRO');
    expect(pro.tierValueWeight).toBe(200);
    expect(pro.entitlements.allow_ai_18d).toBe(true);
    expect(pro.entitlements.allowed_strategies).toContain('AI_SUPER_SYNTHESIS');

    const vndBasic = await request(app).get('/api/v1/plans/BASIC');
    expect(vndBasic.status).toBe(200);
    const basicFix1mVnd = vndBasic.body.data.plan.prices.find(
      (pr: { skuCode: string }) => pr.skuCode === 'BASIC_FIX_1M_VND',
    );
    expect(basicFix1mVnd.amountMinor).toBe(1_250_000);

    const vnpay = res.body.data.paymentProviders.find(
      (pv: { code: string }) => pv.code === 'VNPAY',
    );
    expect(vnpay.supportsNativeRecurring).toBe(false);
    const stripe = res.body.data.paymentProviders.find(
      (pv: { code: string }) => pv.code === 'STRIPE',
    );
    expect(stripe.supportsNativeRecurring).toBe(true);
  });

  it('02. activates one-time 7-day FREE Demo Trial with persistent primary license and blocks second trial', async () => {
    const trial = await request(app)
      .post('/api/v1/subscriptions/trial')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(trial.status).toBe(201);
    expect(trial.body.data.planCode).toBe('FREE');
    expect(trial.body.data.entitlements.allowDemoMt5).toBe(true);
    expect(trial.body.data.entitlements.allowRealMt5).toBe(false);

    const meSub = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(meSub.status).toBe(200);
    expect(meSub.body.data.primaryLicense.license_code).toMatch(/^APEX-/);
    bobPrimaryLicenseCode = meSub.body.data.primaryLicense.license_code;

    const dupTrial = await request(app)
      .post('/api/v1/subscriptions/trial')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(dupTrial.status).toBe(409);
    expect(dupTrial.body.error.code).toBe('TRIAL_NOT_ELIGIBLE');
  });

  it('03. enforces provider recurring capability guards, currency checks, consent, and checkout idempotency without activating before webhook', async () => {
    // VNPAY does NOT support RECURRING -> 422 PROVIDER_DOES_NOT_SUPPORT_RECURRING
    const badRecVnpay = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'BASIC_REC_1M_VND',
        providerCode: 'VNPAY',
        idempotencyKey: 'bob-bad-rec-vnpay',
        recurringConsent: true,
      });
    expect(badRecVnpay.status).toBe(422);
    expect(badRecVnpay.body.error.code).toBe('PROVIDER_DOES_NOT_SUPPORT_RECURRING');

    // PAYPAL does NOT support VND -> 422 PROVIDER_CURRENCY_UNSUPPORTED
    const badCurPaypal = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_VND',
        providerCode: 'PAYPAL',
        idempotencyKey: 'bob-bad-cur-paypal',
      });
    expect(badCurPaypal.status).toBe(422);
    expect(badCurPaypal.body.error.code).toBe('PROVIDER_CURRENCY_UNSUPPORTED');

    // STRIPE RECURRING without recurringConsent:true -> 400 RECURRING_CONSENT_REQUIRED
    const noConsent = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'PRO_REC_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'bob-no-consent',
        recurringConsent: false,
      });
    expect(noConsent.status).toBe(400);
    expect(noConsent.body.error.code).toBe('RECURRING_CONSENT_REQUIRED');

    // Valid FIXED_DURATION VND checkout on VNPAY creates PENDING order ONLY (never activates Real MT5 yet!)
    const checkout1 = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_VND',
        providerCode: 'VNPAY',
        idempotencyKey: 'bob-vnpay-basic-1m',
        billingCountry: 'VN',
      });
    expect(checkout1.status).toBe(201);
    expect(checkout1.body.data.status).toBe('PENDING');
    expect(checkout1.body.data.amountMinor).toBe(1_250_000);
    expect(checkout1.body.data.checkoutUrl).toContain('vnp_SecureHash=');
    bobVnpayOrderNumber = checkout1.body.data.orderNumber;

    // Idempotent replay with same idempotencyKey returns 200 with exact same orderNumber
    const checkoutReplay = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_VND',
        providerCode: 'VNPAY',
        idempotencyKey: 'bob-vnpay-basic-1m',
      });
    expect(checkoutReplay.status).toBe(200);
    expect(checkoutReplay.body.data.orderNumber).toBe(bobVnpayOrderNumber);

    // Confirm Bob is STILL on FREE trial (allow_real_mt5 = false) before webhook!
    const beforeWh = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(beforeWh.body.data.subscription.plan_code).toBe('FREE');
    expect(beforeWh.body.data.entitlements.allow_real_mt5).toBe(false);
  });

  it('04. rejects forged/stale webhooks and settles verified VNPay HMAC-SHA512 webhook idempotently', async () => {
    // Forged signature rejected with 401
    const forged = await request(app)
      .post('/api/v1/payments/webhook/vnpay')
      .set('Content-Type', 'application/json')
      .send(
        JSON.stringify({
          vnp_TxnRef: bobVnpayOrderNumber,
          vnp_TransactionNo: '998877',
          vnp_Amount: '125000000',
          vnp_ResponseCode: '00',
          vnp_SecureHash: 'deadbeef',
        }),
      );
    expect(forged.status).toBe(401);

    // Valid VNPay HMAC-SHA512 webhook (1,250,000 VND * 100 = 125000000)
    const validBody = buildSignedVnpayPayload(
      {
        vnp_Amount: '125000000',
        vnp_CurrCode: 'VND',
        vnp_ResponseCode: '00',
        vnp_TransactionNo: '99887701',
        vnp_TxnRef: bobVnpayOrderNumber,
      },
      process.env.VNPAY_HASH_SECRET!,
    );

    const settled = await request(app)
      .post('/api/v1/payments/webhook/vnpay')
      .set('Content-Type', 'application/json')
      .send(validBody);
    expect(settled.status).toBe(200);
    expect(settled.body.data.processed).toBe(true);

    // Replaying exact same webhook event is idempotently ignored
    const dupWh = await request(app)
      .post('/api/v1/payments/webhook/vnpay')
      .set('Content-Type', 'application/json')
      .send(validBody);
    expect(dupWh.status).toBe(200);
    expect(dupWh.body.data.duplicate).toBe(true);

    // Bob's FREE trial was SUPERSEDED, BASIC is ACTIVE, Real MT5 unlocked, and persistent license_code preserved!
    const afterWh = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(afterWh.body.data.subscription.plan_code).toBe('BASIC');
    expect(afterWh.body.data.subscription.status).toBe('ACTIVE');
    expect(afterWh.body.data.subscription.auto_renew_authorized).toBe(false);
    expect(afterWh.body.data.entitlements.allow_real_mt5).toBe(true);
    expect(afterWh.body.data.primaryLicense.license_code).toBe(bobPrimaryLicenseCode);

    const payHist = await request(app)
      .get('/api/v1/payments/history')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(payHist.body.data.transactions.length).toBe(1);
    expect(payHist.body.data.invoices.length).toBe(1);
    bobVnpayTxId = payHist.body.data.transactions[0].id;
  });

  it('05. quarantines mismatched webhook amounts as QUARANTINED_MISMATCH and ignores out-of-order late failures', async () => {
    // Late out-of-order failure for already-PAID bobVnpayOrderNumber -> IGNORED_STALE
    const lateFailBody = buildSignedVnpayPayload(
      {
        vnp_Amount: '125000000',
        vnp_CurrCode: 'VND',
        vnp_ResponseCode: '24',
        vnp_TransactionNo: '99887702',
        vnp_TxnRef: bobVnpayOrderNumber,
      },
      process.env.VNPAY_HASH_SECRET!,
    );
    const staleRes = await request(app)
      .post('/api/v1/payments/webhook/vnpay')
      .set('Content-Type', 'application/json')
      .send(lateFailBody);
    expect(staleRes.status).toBe(200);
    expect(staleRes.body.data.ignoredStale).toBe(true);

    // Create a $50.00 (5000 cents) USD order for Alice, then send a signed Stripe webhook for only $5.00 (500 cents)!
    const aliceCheckout = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'alice-mismatch-test',
        billingCountry: 'US',
      });
    expect(aliceCheckout.status).toBe(201);

    const mismatchPayload = JSON.stringify({
      id: 'evt_stripe_underpaid_001',
      type: 'checkout.session.completed',
      data: {
        object: {
          id: aliceCheckout.body.data.providerCheckoutRef,
          payment_intent: 'pi_underpaid_001',
          currency: 'USD',
          amount_total: 500, // Only $5.00 instead of $50.00!
          metadata: { orderNumber: aliceCheckout.body.data.orderNumber },
        },
      },
    });
    const sig = buildSignedTimestampedHmacHeader(
      mismatchPayload,
      process.env.STRIPE_WEBHOOK_SECRET!,
    );

    const quarantined = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set('Stripe-Signature', sig)
      .send(mismatchPayload);
    expect(quarantined.status).toBe(200);
    expect(quarantined.body.data.quarantined).toBe(true);

    // Confirm Alice's underpaid order was NOT activated!
    const aliceSub = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    expect(aliceSub.body.data.entitlements).toBeNull();
  });

  it('06. credits 15% non-withdrawable affiliate time, blocks cash withdrawal, and redeems tier-weighted PRO time (HIGH-02)', async () => {
    // Alice earned 15% of Bob's 30d BASIC (weight 100) = 388,800 base seconds
    const affMe = await request(app)
      .get('/api/v1/affiliate/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    expect(affMe.status).toBe(200);
    expect(affMe.body.data.availableBaseSeconds).toBe(388_800);

    // Cash withdrawal is strictly prohibited (403 AFFILIATE_CASH_WITHDRAWAL_PROHIBITED)!
    const withdrawAttempt = await request(app)
      .post('/api/v1/affiliate/withdraw')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({ amount: 100 });
    expect(withdrawAttempt.status).toBe(403);
    expect(withdrawAttempt.body.error.code).toBe('AFFILIATE_CASH_WITHDRAWAL_PROHIBITED');

    // Alice redeems 200,000 base seconds onto PRO (weight 200) -> adds exact +100,000 PRO seconds, leaving 188,800 unredeemed!
    const redeem = await request(app)
      .post('/api/v1/affiliate/extend-time')
      .set('Authorization', `Bearer ${aliceJwt}`)
      .send({
        redeemBaseSeconds: 200_000,
        targetPlanCode: 'PRO',
      });
    expect(redeem.status).toBe(200);
    expect(redeem.body.data.extensionSecondsAdded).toBe(100_000);
    expect(redeem.body.data.remainingBaseSeconds).toBe(188_800);
    expect(redeem.body.data.planCode).toBe('PRO');
  });

  it('07. upgrades FIXED_DURATION BASIC -> RECURRING PRO via Stripe with SUPERSEDED unused prepaid carry-over (HIGH-03)', async () => {
    const upgCheckout = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'PRO_REC_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'bob-upgrade-pro-rec-1m',
        billingCountry: 'US',
        recurringConsent: true,
      });
    expect(upgCheckout.status).toBe(201);
    expect(upgCheckout.body.data.orderType).toBe('PLAN_UPGRADE');

    const stripeSuccessBody = JSON.stringify({
      id: 'evt_stripe_bob_upgrade_01',
      type: 'checkout.session.completed',
      data: {
        object: {
          id: upgCheckout.body.data.providerCheckoutRef,
          payment_intent: 'pi_stripe_bob_pro_01',
          subscription: 'sub_stripe_bob_pro_mandate_01',
          currency: 'USD',
          amount_total: 10_000, // $100.00
          metadata: { orderNumber: upgCheckout.body.data.orderNumber },
        },
      },
    });
    const sig = buildSignedTimestampedHmacHeader(
      stripeSuccessBody,
      process.env.STRIPE_WEBHOOK_SECRET!,
    );

    const whRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set('Stripe-Signature', sig)
      .send(stripeSuccessBody);
    expect(whRes.status).toBe(200);
    expect(whRes.body.data.processed).toBe(true);

    const bobMe = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobMe.body.data.subscription.plan_code).toBe('PRO');
    expect(bobMe.body.data.subscription.billing_model).toBe('RECURRING');
    expect(bobMe.body.data.subscription.auto_renew_authorized).toBe(true);
    expect(bobMe.body.data.entitlements.allow_ai_18d).toBe(true);
    expect(bobMe.body.data.primaryLicense.license_code).toBe(bobPrimaryLicenseCode);

    // 30d PRO purchased + ~15d carried over from ~30d remaining BASIC (weight 100 -> 200) = ~44.9+ days!
    const daysRemaining =
      (new Date(bobMe.body.data.subscription.current_period_end).getTime() - Date.now()) /
      86_400_000;
    expect(daysRemaining).toBeGreaterThan(44);

    const payHist = await request(app)
      .get('/api/v1/payments/history')
      .set('Authorization', `Bearer ${bobJwt}`);
    bobStripeTxId = payHist.body.data.transactions.find(
      (t: { provider_code: string }) => t.provider_code === 'STRIPE',
    ).id;
  });

  it('08. processes off-session Cycle 2 SUBSCRIPTION_RENEWED, failed renewal PAST_DUE grace, and user cancellation', async () => {
    const renewalBody = JSON.stringify({
      id: 'evt_stripe_bob_cycle2_paid',
      type: 'invoice.paid',
      data: {
        object: {
          id: 'in_stripe_cycle2',
          payment_intent: 'pi_stripe_bob_cycle2',
          subscription: 'sub_stripe_bob_pro_mandate_01',
          currency: 'USD',
          amount_paid: 10_000,
        },
      },
    });
    const renewalRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(renewalBody, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(renewalBody);
    expect(renewalRes.status).toBe(200);
    expect(renewalRes.body.data.processed).toBe(true);

    // Cycle 3 payment fails -> subscription enters PAST_DUE 5-day grace period while retaining trade permission
    const failBody = JSON.stringify({
      id: 'evt_stripe_bob_cycle3_failed',
      type: 'invoice.payment_failed',
      data: {
        object: {
          id: 'in_stripe_cycle3_fail',
          subscription: 'sub_stripe_bob_pro_mandate_01',
          currency: 'USD',
          amount_paid: 10_000,
        },
      },
    });
    const failRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(failBody, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(failBody);
    expect(failRes.status).toBe(200);

    const bobPastDue = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobPastDue.body.data.subscription.status).toBe('PAST_DUE');
    expect(bobPastDue.body.data.entitlements.effective_status).toBe('GRACE_PAST_DUE');
    expect(bobPastDue.body.data.entitlements.can_execute_new_trades).toBe(true);

    // Bob schedules cancellation at period end
    const cancelRes = await request(app)
      .post('/api/v1/subscriptions/cancel')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({ immediate: false });
    expect(cancelRes.status).toBe(200);
    expect(cancelRes.body.data.cancelAtPeriodEnd).toBe(true);
  });

  it('09. executes audited Admin refunds (PENDING_MANUAL_SETTLEMENT on VNPay & programmatic on Stripe) with Two-Stage 15% Affiliate Clawback', async () => {
    // First have Alice redeem ALL remaining unredeemed affiliate seconds so Stage 2 subscription pullback is exercised!
    const aliceAffBefore = await request(app)
      .get('/api/v1/affiliate/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    if (aliceAffBefore.body.data.availableBaseSeconds > 0) {
      await request(app)
        .post('/api/v1/affiliate/extend-time')
        .set('Authorization', `Bearer ${aliceJwt}`)
        .send({});
    }

    const aliceSubBeforeClaw = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    const aliceEndBeforeMs = new Date(
      aliceSubBeforeClaw.body.data.subscription.current_period_end,
    ).getTime();

    // 1. Admin refunds Bob's VNPAY transaction -> PENDING_MANUAL_SETTLEMENT + Stage 2 pullback on Alice's PRO sub!
    const vnpRefund = await request(app)
      .post(`/api/v1/admin/payments/${bobVnpayTxId}/refund`)
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({
        reason: 'Customer requested VND bank refund',
        idempotencyKey: 'admin-refund-vnpay-bob-1',
        justification: 'Approved manual VNPay settlement refund',
      });
    expect(vnpRefund.status).toBe(200);
    expect(vnpRefund.body.data.status).toBe('PENDING_MANUAL_SETTLEMENT');
    expect(vnpRefund.body.data.affiliateBaseSecondsClawedBack).toBe(388_800);

    const aliceSubAfterClaw = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    const aliceEndAfterMs = new Date(
      aliceSubAfterClaw.body.data.subscription.current_period_end,
    ).getTime();
    expect(aliceEndAfterMs).toBeLessThan(aliceEndBeforeMs);

    // 2. Admin refunds Bob's initial Stripe PRO transaction -> programmatic SUCCEEDED
    const stripeRefund = await request(app)
      .post(`/api/v1/admin/payments/${bobStripeTxId}/refund`)
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({
        reason: 'Approved PRO subscription refund',
        idempotencyKey: 'admin-refund-stripe-bob-1',
        justification: 'Approved Stripe refund and revocation',
      });
    expect(stripeRefund.status).toBe(200);
    expect(stripeRefund.body.data.status).toBe('SUCCEEDED');

    // Bob's PRO subscription is now REFUNDED and can_execute_new_trades is revoked (false)!
    const bobAfterRefund = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${bobJwt}`);
    expect(bobAfterRefund.body.data.subscription.status).toBe('REFUNDED');
    expect(bobAfterRefund.body.data.entitlements.can_execute_new_trades).toBe(false);
    expect(bobAfterRefund.body.data.primaryLicense.status).toBe('EXPIRED');
  });

  it('10. sweeps expired subscriptions, enforces cross-tenant billing RLS isolation, and preserves global audit hash chain', async () => {
    // Force Alice's active subscription past current_period_end and run audited expiry sweeper
    await withPrivilegedContext(pool, 'SYSTEM', aliceId, async ({ client }) => {
      await client.query(
        `UPDATE public.subscriptions
            SET current_period_start = NOW() - INTERVAL '10 days',
                current_period_end = NOW() - INTERVAL '1 minute'
          WHERE user_id = $1 AND status = 'ACTIVE'`,
        [aliceId],
      );
    });

    const sweepRes = await request(app)
      .post('/api/v1/admin/subscriptions/sweep-expired')
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({ justification: 'Scheduled expiry verification sweep' });
    expect(sweepRes.status).toBe(200);
    expect(sweepRes.body.data.sweptCount).toBeGreaterThanOrEqual(1);

    const aliceExpired = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    expect(aliceExpired.body.data.subscription.status).toBe('EXPIRED');
    expect(aliceExpired.body.data.entitlements.effective_status).toBe('RESTRICTED_EXPIRED');
    expect(aliceExpired.body.data.entitlements.can_execute_new_trades).toBe(false);

    // Cross-tenant isolation: Alice never sees Bob's paid invoices or transactions
    const alicePayments = await request(app)
      .get('/api/v1/payments/history')
      .set('Authorization', `Bearer ${aliceJwt}`);
    expect(alicePayments.body.data.invoices.length).toBe(0);
    expect(alicePayments.body.data.transactions.length).toBe(0);

    const chain = await verifyAuditHashChain(pool);
    expect(chain.valid).toBe(true);
    expect(chain.totalEntries).toBeGreaterThanOrEqual(20);
  });

  it('11. recovers FAILED webhook attempts on retry, deduplicates Cycle-1 Stripe invoice.paid sharing payment_intent, and blocks renewals on CANCELLED subs (HIGH-T07-01)', async () => {
    // Register & verify a clean customer Charlie for isolated Rev 2 edge-case verification
    const regCharlie = await request(app).post('/api/v1/auth/register').send({
      email: 'charlie.rev2@aurafx.io',
      password: 'CharlieRev2Pass#2026!',
      fullName: 'Charlie Rev2',
      countryCode: 'US',
      preferredCurrency: 'USD',
      referralCode: aliceRefCode,
      acceptRiskDisclosure: true,
    });
    const charlieId = regCharlie.body.data.userId as string;
    const charlieTok = getCapturedOutboxForTest('charlie.rev2@aurafx.io', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: charlieTok });
    const loginCharlie = await request(app).post('/api/v1/auth/login').send({
      email: 'charlie.rev2@aurafx.io',
      password: 'CharlieRev2Pass#2026!',
    });
    const charlieJwt = loginCharlie.body.data.accessToken as string;

    const checkout = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${charlieJwt}`)
      .send({
        skuCode: 'PRO_REC_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'charlie-pro-rec-1m-retry',
        billingCountry: 'US',
        recurringConsent: true,
      });
    expect(checkout.status).toBe(201);
    const orderNumber = checkout.body.data.orderNumber as string;

    // Pre-insert a FAILED payment_webhook_events row with event ID evt_stripe_charlie_retry_01 to simulate a prior transient DB failure
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const provRes = await client.query<{ id: string }>(
        `SELECT id FROM public.payment_providers WHERE code = 'STRIPE'`,
      );
      await client.query(
        `INSERT INTO public.payment_webhook_events (
           id, payment_provider_id, provider_code, provider_event_id,
           event_type, signature_verified, processing_status, error_message, payload_redacted, payload_sha256
         )
         VALUES ($1, $2, 'STRIPE', 'evt_stripe_charlie_retry_01', 'PAYMENT_SUCCEEDED', TRUE, 'FAILED', 'Simulated transient failure', '{}'::jsonb, $3)`,
        [uuidv7(), provRes.rows[0]!.id, 'a'.repeat(64)],
      );
    });

    // Gateway retries evt_stripe_charlie_retry_01 -> MUST re-execute and settle instead of dropping!
    const retryPayload = JSON.stringify({
      id: 'evt_stripe_charlie_retry_01',
      type: 'checkout.session.completed',
      data: {
        object: {
          id: checkout.body.data.providerCheckoutRef,
          payment_intent: 'pi_charlie_cycle1_shared',
          subscription: 'sub_stripe_charlie_mandate_01',
          currency: 'USD',
          amount_total: 10_000,
          metadata: { orderNumber },
        },
      },
    });
    const retryRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(retryPayload, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(retryPayload);
    expect(retryRes.status).toBe(200);
    expect(retryRes.body.data.processed).toBe(true);

    const subAfterCycle1 = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${charlieJwt}`);
    expect(subAfterCycle1.body.data.subscription.status).toBe('ACTIVE');
    const periodEndCycle1 = subAfterCycle1.body.data.subscription.current_period_end as string;

    // Stripe immediately sends Cycle-1 `invoice.paid` sharing the EXACT same payment_intent `pi_charlie_cycle1_shared` -> MUST deduplicate!
    const cycle1InvoicePaid = JSON.stringify({
      id: 'evt_stripe_charlie_cycle1_invoice_paid',
      type: 'invoice.paid',
      data: {
        object: {
          id: 'in_charlie_cycle1',
          payment_intent: 'pi_charlie_cycle1_shared',
          subscription: 'sub_stripe_charlie_mandate_01',
          currency: 'USD',
          amount_paid: 10_000,
        },
      },
    });
    const dupCycle1Res = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(cycle1InvoicePaid, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(cycle1InvoicePaid);
    expect(dupCycle1Res.status).toBe(200);
    expect(dupCycle1Res.body.data.duplicate).toBe(true);

    const subAfterDupInvoice = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${charlieJwt}`);
    expect(subAfterDupInvoice.body.data.subscription.current_period_end).toBe(periodEndCycle1);

    // Charlie cancels immediately -> status becomes CANCELLED & auto_renew_authorized = false
    const immCancel = await request(app)
      .post('/api/v1/subscriptions/cancel')
      .set('Authorization', `Bearer ${charlieJwt}`)
      .send({ immediate: true });
    expect(immCancel.status).toBe(200);
    expect(immCancel.body.data.status).toBe('CANCELLED');

    // Late/rogue `invoice.paid` arrives for CANCELLED mandate -> MUST be IGNORED_STALE and NEVER reactivate!
    const rogueRenewal = JSON.stringify({
      id: 'evt_stripe_charlie_rogue_renewal',
      type: 'invoice.paid',
      data: {
        object: {
          id: 'in_charlie_rogue',
          payment_intent: 'pi_charlie_rogue_02',
          subscription: 'sub_stripe_charlie_mandate_01',
          currency: 'USD',
          amount_paid: 10_000,
        },
      },
    });
    const rogueRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(rogueRenewal, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(rogueRenewal);
    expect(rogueRes.status).toBe(200);
    expect(rogueRes.body.data.ignoredStale).toBe(true);

    const subStillCancelled = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${charlieJwt}`);
    expect(subStillCancelled.body.data.subscription.status).toBe('CANCELLED');
    expect(subStillCancelled.body.data.entitlements.can_execute_new_trades).toBe(false);
    expect(charlieId).toBeTruthy();
  });

  it('12. enforces fail-closed PayPal event mapping & dedicated secret, redirect URL allowlist, and checkout idempotency payload match (HIGH-T07-02, MED-T06-02)', async () => {
    // 1. Untrusted redirect origin rejected with 400 INVALID_REDIRECT_ORIGIN
    const evilRedirect = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_USD',
        providerCode: 'PAYPAL',
        idempotencyKey: 'bob-evil-redirect-1',
        successRedirectUrl: 'https://evil-phishing.example.com/steal',
      });
    expect(evilRedirect.status).toBe(400);
    expect(evilRedirect.body.error.code).toBe('INVALID_REDIRECT_ORIGIN');

    // 2. Valid PayPal checkout + reusing same idempotencyKey with different SKU rejected with 409 IDEMPOTENCY_KEY_PAYLOAD_MISMATCH
    const ppCheckout = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_USD',
        providerCode: 'PAYPAL',
        idempotencyKey: 'bob-paypal-idem-check-1',
        successRedirectUrl: 'http://localhost:5173/dashboard?paid=1',
      });
    expect(ppCheckout.status).toBe(201);

    const idemMismatch = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${bobJwt}`)
      .send({
        skuCode: 'PRO_FIX_1M_USD',
        providerCode: 'PAYPAL',
        idempotencyKey: 'bob-paypal-idem-check-1',
      });
    expect(idemMismatch.status).toBe(409);
    expect(idemMismatch.body.error.code).toBe('IDEMPOTENCY_KEY_PAYLOAD_MISMATCH');

    // 3. PayPal webhook NEVER falls back to SANDBOX_SIM_WEBHOOK_SECRET when PAYPAL_CLIENT_SECRET is empty
    const prevPaypalSecret = process.env.PAYPAL_CLIENT_SECRET;
    process.env.PAYPAL_CLIENT_SECRET = '';
    try {
      const fallbackAttemptBody = JSON.stringify({
        id: 'WH-PP-FALLBACK-01',
        event_type: 'PAYMENT.CAPTURE.COMPLETED',
        resource: {
          id: 'CAP-001',
          custom_id: ppCheckout.body.data.orderNumber,
          currency_code: 'USD',
          amount_minor: 5000,
        },
      });
      const signedWithSandbox = buildSignedTimestampedHmacHeader(
        fallbackAttemptBody,
        process.env.SANDBOX_SIM_WEBHOOK_SECRET!,
      );
      const noFallbackRes = await request(app)
        .post('/api/v1/payments/webhook/paypal')
        .set('Content-Type', 'application/json')
        .set('X-Paypal-Hmac-Signature', signedWithSandbox)
        .send(fallbackAttemptBody);
      expect(noFallbackRes.status).toBe(503);
      expect(noFallbackRes.body.error.code).toBe('WEBHOOK_SECRET_NOT_CONFIGURED');

      // Configure dedicated ephemeral PayPal secret for negative event-type checks
      const dedicatedPpSecret = crypto.randomBytes(24).toString('hex');
      process.env.PAYPAL_CLIENT_SECRET = dedicatedPpSecret;

      // 4. Unknown PayPal event_type rejected fail-closed with 400 WEBHOOK_UNSUPPORTED_EVENT_TYPE
      const unknownEventBody = JSON.stringify({
        id: 'WH-PP-UNKNOWN-01',
        event_type: 'PAYMENT.CAPTURE.PENDING',
        resource: {
          id: 'CAP-002',
          custom_id: ppCheckout.body.data.orderNumber,
          currency_code: 'USD',
          amount_minor: 5000,
        },
      });
      const unknownRes = await request(app)
        .post('/api/v1/payments/webhook/paypal')
        .set('Content-Type', 'application/json')
        .set(
          'X-Paypal-Hmac-Signature',
          buildSignedTimestampedHmacHeader(unknownEventBody, dedicatedPpSecret),
        )
        .send(unknownEventBody);
      expect(unknownRes.status).toBe(400);
      expect(unknownRes.body.error.code).toBe('WEBHOOK_UNSUPPORTED_EVENT_TYPE');

      // 5. PayPal PAYMENT.CAPTURE.DENIED maps to PAYMENT_FAILED and marks order FAILED (NEVER activates subscription!)
      const deniedBody = JSON.stringify({
        id: 'WH-PP-DENIED-01',
        event_type: 'PAYMENT.CAPTURE.DENIED',
        resource: {
          id: 'CAP-DENIED-003',
          custom_id: ppCheckout.body.data.orderNumber,
          currency_code: 'USD',
          amount_minor: 5000,
        },
      });
      const deniedRes = await request(app)
        .post('/api/v1/payments/webhook/paypal')
        .set('Content-Type', 'application/json')
        .set(
          'X-Paypal-Hmac-Signature',
          buildSignedTimestampedHmacHeader(deniedBody, dedicatedPpSecret),
        )
        .send(deniedBody);
      expect(deniedRes.status).toBe(200);
      expect(deniedRes.body.data.eventType).toBe('PAYMENT_FAILED');

      const bobHistory = await request(app)
        .get('/api/v1/payments/history')
        .set('Authorization', `Bearer ${bobJwt}`);
      const failedOrder = bobHistory.body.data.orders.find(
        (o: { order_number: string }) => o.order_number === ppCheckout.body.data.orderNumber,
      );
      expect(failedOrder.status).toBe('FAILED');
    } finally {
      if (prevPaypalSecret === undefined) {
        delete process.env.PAYPAL_CLIENT_SECRET;
      } else {
        process.env.PAYPAL_CLIENT_SECRET = prevPaypalSecret;
      }
    }
  });

  it('13. replays Admin refund idempotency keys cleanly and deduplicates post-admin-refund charge.refunded webhooks with 100% clawback cap (HIGH-T06-01)', async () => {
    // Replaying the exact same Admin refund idempotencyKey from test 09 returns 200 idempotentReplay:true instead of 422!
    const replayStripeRefund = await request(app)
      .post(`/api/v1/admin/payments/${bobStripeTxId}/refund`)
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({
        reason: 'Approved PRO subscription refund',
        idempotencyKey: 'admin-refund-stripe-bob-1',
        justification: 'Approved Stripe refund and revocation',
      });
    expect(replayStripeRefund.status).toBe(200);
    expect(replayStripeRefund.body.data.idempotentReplay).toBe(true);
    expect(replayStripeRefund.body.data.status).toBe('SUCCEEDED');

    // Using the same idempotencyKey against a DIFFERENT transaction is rejected with 409
    const crossTxReplay = await request(app)
      .post(`/api/v1/admin/payments/${bobVnpayTxId}/refund`)
      .set('Authorization', `Bearer ${adminJwt}`)
      .send({
        reason: 'Mismatched tx replay',
        idempotencyKey: 'admin-refund-stripe-bob-1',
        justification: 'Testing cross-transaction idempotency mismatch',
      });
    expect(crossTxReplay.status).toBe(409);
    expect(crossTxReplay.body.error.code).toBe('IDEMPOTENCY_KEY_PAYLOAD_MISMATCH');

    // Now Stripe sends asynchronous `charge.refunded` webhook for `pi_stripe_bob_pro_01` after Admin refund already settled -> MUST be IGNORED_DUPLICATE with zero extra clawback!
    const aliceAffBefore = await request(app)
      .get('/api/v1/affiliate/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    const clawCountBefore = aliceAffBefore.body.data.events.filter(
      (e: { event_type: string }) => e.event_type === 'CLAWED_BACK',
    ).length;

    const chargeRefundedPayload = JSON.stringify({
      id: 'evt_stripe_bob_pro_async_refund_wh',
      type: 'charge.refunded',
      data: {
        object: {
          id: 'ch_stripe_bob_pro_01',
          payment_intent: 'pi_stripe_bob_pro_01',
          currency: 'USD',
          amount_refunded: 10_000,
          refunds: {
            data: [{ id: 're_async_after_admin_01', amount: 10_000 }],
          },
        },
      },
    });
    const whRefundRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(chargeRefundedPayload, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(chargeRefundedPayload);
    expect(whRefundRes.status).toBe(200);
    expect(whRefundRes.body.data.duplicate).toBe(true);

    const aliceAffAfter = await request(app)
      .get('/api/v1/affiliate/me')
      .set('Authorization', `Bearer ${aliceJwt}`);
    const clawCountAfter = aliceAffAfter.body.data.events.filter(
      (e: { event_type: string }) => e.event_type === 'CLAWED_BACK',
    ).length;
    expect(clawCountAfter).toBe(clawCountBefore);
  });

  it('14. lazily expires overdue subscriptions on GET /subscriptions/me while preserving device bindings across renewal, and prunes excess devices/MT5 accounts on PRO -> BASIC downgrade (HIGH-T06-02, MED-T06-01)', async () => {
    // Register & verify Dana on PRO (max_devices = 2, max_real_mt5_accounts = 3)
    const regDana = await request(app).post('/api/v1/auth/register').send({
      email: 'dana.downgrade@aurafx.io',
      password: 'DanaDowngradePass#2026!',
      fullName: 'Dana Downgrade',
      countryCode: 'US',
      preferredCurrency: 'USD',
      acceptRiskDisclosure: true,
    });
    const danaId = regDana.body.data.userId as string;
    const danaTok = getCapturedOutboxForTest('dana.downgrade@aurafx.io', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: danaTok });
    const loginDana = await request(app).post('/api/v1/auth/login').send({
      email: 'dana.downgrade@aurafx.io',
      password: 'DanaDowngradePass#2026!',
    });
    const danaJwt = loginDana.body.data.accessToken as string;

    // Purchase PRO_FIX_1M_USD via Stripe
    const proCo = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${danaJwt}`)
      .send({
        skuCode: 'PRO_FIX_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'dana-pro-1m-init',
      });
    const proWhBody = JSON.stringify({
      id: 'evt_dana_pro_init_01',
      type: 'checkout.session.completed',
      data: {
        object: {
          id: proCo.body.data.providerCheckoutRef,
          payment_intent: 'pi_dana_pro_init_01',
          currency: 'USD',
          amount_total: 10_000,
          metadata: { orderNumber: proCo.body.data.orderNumber },
        },
      },
    });
    await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(proWhBody, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(proWhBody);

    // Seed 2 ACTIVE device activations (+ device_sessions) and 3 ACTIVE REAL mt5_accounts under Dana's PRO quota
    let devOldId = '';
    let devNewId = '';
    await withPrivilegedContext(pool, 'SYSTEM', danaId, async ({ client }) => {
      const licRes = await client.query<{ id: string }>(
        `SELECT id FROM public.licenses WHERE user_id = $1 AND is_primary = TRUE`,
        [danaId],
      );
      const licId = licRes.rows[0]!.id;
      devOldId = uuidv7();
      devNewId = uuidv7();

      await client.query(
        `INSERT INTO public.devices (id, user_id, device_label, public_key_pem, public_key_fingerprint, hwid_signal_hash, os_version, status)
         VALUES
           ($1, $3, 'Dana-VPS-1', 'PEM1', $4, $5, 'Windows 11', 'ACTIVE'),
           ($2, $3, 'Dana-VPS-2', 'PEM2', $6, $7, 'Windows 11', 'ACTIVE')`,
        [
          devOldId,
          devNewId,
          danaId,
          crypto.randomBytes(32).toString('hex'),
          crypto.randomBytes(32).toString('hex'),
          crypto.randomBytes(32).toString('hex'),
          crypto.randomBytes(32).toString('hex'),
        ],
      );

      await client.query(
        `INSERT INTO public.device_sessions (id, device_id, user_id, token_family_id, refresh_token_hash, ip_address, expires_at)
         VALUES
           ($1, $3, $5, $6, $7, '127.0.0.1', NOW() + INTERVAL '7 days'),
           ($2, $4, $5, $8, $9, '127.0.0.1', NOW() + INTERVAL '7 days')`,
        [
          uuidv7(),
          uuidv7(),
          devOldId,
          devNewId,
          danaId,
          uuidv7(),
          crypto.randomBytes(32).toString('hex'),
          uuidv7(),
          crypto.randomBytes(32).toString('hex'),
        ],
      );

      await client.query(
        `INSERT INTO public.license_activations (id, license_id, device_id, user_id, status, activated_at, last_revalidated_at)
         VALUES
           ($1, $3, $4, $6, 'ACTIVE', NOW() - INTERVAL '2 hours', NOW() - INTERVAL '2 hours'),
           ($2, $3, $5, $6, 'ACTIVE', NOW() - INTERVAL '5 minutes', NOW() - INTERVAL '5 minutes')`,
        [uuidv7(), uuidv7(), licId, devOldId, devNewId, danaId],
      );

      for (let i = 1; i <= 3; i += 1) {
        await client.query(
          `INSERT INTO public.mt5_accounts (id, user_id, license_id, mt5_login, broker_name, broker_server, account_mode, status, last_synced_at)
           VALUES ($1, $2, $3, $4, 'Exness', 'Exness-MT5Real', 'REAL', 'ACTIVE', NOW() - ($5 || ' minutes')::interval)`,
          [uuidv7(), danaId, licId, `8800110${i}`, String(i * 10)],
        );
      }

      // Age Dana's PRO subscription past current_period_end WITHOUT running admin sweeper!
      await client.query(
        `UPDATE public.subscriptions
            SET current_period_start = NOW() - INTERVAL '31 days',
                current_period_end = NOW() - INTERVAL '2 minutes'
          WHERE user_id = $1 AND status = 'ACTIVE'`,
        [danaId],
      );
    });

    // 1. Lazy wall-clock expiry on GET /api/v1/subscriptions/me immediately transitions to EXPIRED & can_execute_new_trades=false (MED-T06-01)
    const lazyExp = await request(app)
      .get('/api/v1/subscriptions/me')
      .set('Authorization', `Bearer ${danaJwt}`);
    expect(lazyExp.status).toBe(200);
    expect(lazyExp.body.data.subscription.status).toBe('EXPIRED');
    expect(lazyExp.body.data.entitlements.can_execute_new_trades).toBe(false);
    expect(lazyExp.body.data.primaryLicense.status).toBe('EXPIRED');

    // 2. Verify Rule 6: both license_activations remain ACTIVE during temporary expiry so renewal does NOT force re-pairing!
    await withPrivilegedContext(pool, 'SYSTEM', danaId, async ({ client }) => {
      const actCount = await client.query<{ cnt: string }>(
        `SELECT COUNT(*)::TEXT AS cnt FROM public.license_activations WHERE user_id = $1 AND status = 'ACTIVE'`,
        [danaId],
      );
      expect(Number(actCount.rows[0]!.cnt)).toBe(2);
    });

    // 3. Dana now purchases BASIC_FIX_1M_USD (downgrade: max_devices = 1, max_real_mt5_accounts = 1) -> excess device & excess 2 REAL MT5 accounts are pruned!
    const basicCo = await request(app)
      .post('/api/v1/subscriptions/checkout')
      .set('Authorization', `Bearer ${danaJwt}`)
      .send({
        skuCode: 'BASIC_FIX_1M_USD',
        providerCode: 'STRIPE',
        idempotencyKey: 'dana-downgrade-basic-1m',
      });
    const basicWhBody = JSON.stringify({
      id: 'evt_dana_basic_downgrade_01',
      type: 'checkout.session.completed',
      data: {
        object: {
          id: basicCo.body.data.providerCheckoutRef,
          payment_intent: 'pi_dana_basic_downgrade_01',
          currency: 'USD',
          amount_total: 5_000,
          metadata: { orderNumber: basicCo.body.data.orderNumber },
        },
      },
    });
    const dgWhRes = await request(app)
      .post('/api/v1/payments/webhook/stripe')
      .set('Content-Type', 'application/json')
      .set(
        'Stripe-Signature',
        buildSignedTimestampedHmacHeader(basicWhBody, process.env.STRIPE_WEBHOOK_SECRET!),
      )
      .send(basicWhBody);
    expect(dgWhRes.status).toBe(200);
    expect(dgWhRes.body.data.processed).toBe(true);

    await withPrivilegedContext(pool, 'SYSTEM', danaId, async ({ client }) => {
      const acts = await client.query<{ device_id: string; status: string }>(
        `SELECT device_id, status FROM public.license_activations WHERE user_id = $1`,
        [danaId],
      );
      const activeActs = acts.rows.filter((a) => a.status === 'ACTIVE');
      const deactActs = acts.rows.filter((a) => a.status === 'DEACTIVATED');
      expect(activeActs.length).toBe(1);
      expect(activeActs[0]!.device_id).toBe(devNewId);
      expect(deactActs.length).toBe(1);
      expect(deactActs[0]!.device_id).toBe(devOldId);

      // Excess device's session was revoked
      const oldDevSess = await client.query<{ revoked_at: Date | null }>(
        `SELECT revoked_at FROM public.device_sessions WHERE device_id = $1`,
        [devOldId],
      );
      expect(oldDevSess.rows[0]!.revoked_at).not.toBeNull();

      // Excess 2 REAL MT5 accounts transitioned to SUSPENDED_QUOTA, keeping most-recently-synced 1 ACTIVE
      const mt5s = await client.query<{ status: string }>(
        `SELECT status FROM public.mt5_accounts WHERE user_id = $1`,
        [danaId],
      );
      expect(mt5s.rows.filter((m) => m.status === 'ACTIVE').length).toBe(1);
      expect(mt5s.rows.filter((m) => m.status === 'SUSPENDED_QUOTA').length).toBe(2);
    });

    const finalChain = await verifyAuditHashChain(pool);
    expect(finalChain.valid).toBe(true);
  });
});
