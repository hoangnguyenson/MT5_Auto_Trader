import crypto from 'node:crypto';
import { hash as argon2Hash } from '@node-rs/argon2';
import pg from 'pg';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { ensureLocalPg16 } from '../scripts/ensure_local_pg16.ts';
import { getDatabaseEnv } from '../src/config/env.ts';
import { appendAuditLog, verifyAuditHashChain } from '../src/db/audit.ts';
import {
  createAppDatabasePool,
  withLookupBootstrapContext,
  withPrivilegedContext,
  withTenantContext,
} from '../src/db/client.ts';
import { rollbackAllMigrationsForTest, runMigrations } from '../src/db/migrate.ts';
import { CANONICAL_41_TABLES, uuidv7 } from '../src/db/schema/index.ts';
import { seedDatabase } from '../src/db/seed.ts';

describe('TASK 03 — PostgreSQL 16 Multi-Tenant Database Foundation', () => {
  let pool: pg.Pool;
  let testMigUrl: string;
  let testAppUrl: string;

  const userAId = uuidv7();
  const userBId = uuidv7();
  const adminUserId = uuidv7();
  let basicPlanId = '';
  let proPlanId = '';
  let basicFixedUsdPriceId = '';
  let proRecurringUsdPriceId = '';
  let stripeProviderId = '';

  beforeAll(async () => {
    await ensureLocalPg16();
    const env = getDatabaseEnv();
    testMigUrl = env.testMigrationDatabaseUrl;
    testAppUrl = env.testAppDatabaseUrl;

    await rollbackAllMigrationsForTest(testMigUrl);
    const migResult = await runMigrations(testMigUrl);
    expect(migResult.applied).toEqual([
      '0001_initial_foundation.sql',
      '0002_triggers_roles_and_rls.sql',
    ]);

    pool = createAppDatabasePool(testAppUrl, 16);

    const firstSeed = await seedDatabase(pool);
    const secondSeed = await seedDatabase(pool);
    expect(secondSeed).toEqual(firstSeed);
    expect(firstSeed.rolesCount).toBe(3);
    expect(firstSeed.plansCount).toBe(3);
    expect(firstSeed.planPricesCount).toBe(34);

    await withLookupBootstrapContext(pool, async ({ client }) => {
      const plansRes = await client.query<{ id: string; code: string }>(
        `SELECT id, code FROM public.plans WHERE code IN ('BASIC', 'PRO')`,
      );
      basicPlanId = plansRes.rows.find((r) => r.code === 'BASIC')!.id;
      proPlanId = plansRes.rows.find((r) => r.code === 'PRO')!.id;

      const pricesRes = await client.query<{ id: string; sku_code: string }>(
        `SELECT id, sku_code FROM public.plan_prices
          WHERE sku_code IN ('BASIC_FIX_1M_USD', 'PRO_REC_1M_USD')`,
      );
      basicFixedUsdPriceId = pricesRes.rows.find((r) => r.sku_code === 'BASIC_FIX_1M_USD')!.id;
      proRecurringUsdPriceId = pricesRes.rows.find((r) => r.sku_code === 'PRO_REC_1M_USD')!.id;

      const provRes = await client.query<{ id: string }>(
        `SELECT id FROM public.payment_providers WHERE code = 'STRIPE'`,
      );
      stripeProviderId = provRes.rows[0]!.id;
    });
  }, 45_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. initializes all 41 canonical tables with ENABLE + FORCE RLS and blocks direct app_login table access', async () => {
    const rawClient = await pool.connect();
    try {
      await expect(rawClient.query('SELECT * FROM public.plans')).rejects.toMatchObject({
        code: '42501',
      });
    } finally {
      rawClient.release();
    }

    const rerun = await runMigrations(testMigUrl);
    expect(rerun.applied).toEqual([]);
    expect(rerun.skipped).toEqual([
      '0001_initial_foundation.sql',
      '0002_triggers_roles_and_rls.sql',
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
      const names = new Set(res.rows.map((r) => r.relname));
      for (const expected of CANONICAL_41_TABLES) {
        expect(names.has(expected)).toBe(true);
      }
      for (const row of res.rows) {
        expect(row.relrowsecurity).toBe(true);
        expect(row.relforcerowsecurity).toBe(true);
      }
    });
  });

  it('02. creates Argon2id tenant users and rejects duplicate, uppercase, and self-referred accounts', async () => {
    const pwHash = await argon2Hash('StrongTraderPass#2026!');
    expect(pwHash.startsWith('$argon2id$')).toBe(true);

    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `INSERT INTO public.users (id, email, password_hash, status, email_verified_at)
         VALUES ($1, 'alice@aurafx.vn', $2, 'ACTIVE', NOW()),
                ($3, 'admin@aurafx.vn', $2, 'ACTIVE', NOW())`,
        [userAId, pwHash, adminUserId],
      );
      await client.query(
        `INSERT INTO public.user_profiles (user_id, full_name, country_code, preferred_currency, referral_code)
         VALUES ($1, 'Alice Trader', 'VN', 'VND', 'ALICE15'),
                ($2, 'System Admin', 'VN', 'USD', 'ADMIN00')`,
        [userAId, adminUserId],
      );
      await client.query(
        `INSERT INTO public.users (id, email, password_hash, status, referred_by_user_id)
         VALUES ($1, 'bob@aurafx.io', $2, 'ACTIVE', $3)`,
        [userBId, pwHash, userAId],
      );
      await client.query(
        `INSERT INTO public.user_profiles (user_id, full_name, country_code, preferred_currency, referral_code)
         VALUES ($1, 'Bob Global', 'US', 'USD', 'BOB15')`,
        [userBId],
      );
    });

    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(
          `INSERT INTO public.users (id, email, password_hash) VALUES ($1, 'alice@aurafx.vn', $2)`,
          [uuidv7(), pwHash],
        ),
      ),
    ).rejects.toMatchObject({ code: '23505' });

    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(
          `INSERT INTO public.users (id, email, password_hash) VALUES ($1, 'MixedCase@aurafx.vn', $2)`,
          [uuidv7(), pwHash],
        ),
      ),
    ).rejects.toMatchObject({ code: '23514' });

    const selfId = uuidv7();
    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(
          `INSERT INTO public.users (id, email, password_hash, referred_by_user_id)
           VALUES ($1, 'self@aurafx.vn', $2, $1)`,
          [selfId, pwHash],
        ),
      ),
    ).rejects.toMatchObject({ code: '23514' });
  });

  it('03. enforces FIXED_DURATION vs RECURRING consent constraints on subscriptions', async () => {
    await expect(
      withTenantContext(pool, userAId, ({ client }) =>
        client.query(
          `INSERT INTO public.subscriptions (
             id, user_id, plan_id, plan_price_id, billing_model, status, currency,
             auto_renew_authorized, current_period_start, current_period_end
           )
           VALUES ($1, $2, $3, $4, 'FIXED_DURATION', 'ACTIVE', 'USD', TRUE, NOW(), NOW() + INTERVAL '30 days')`,
          [uuidv7(), userAId, basicPlanId, basicFixedUsdPriceId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23514' });

    await expect(
      withTenantContext(pool, userAId, ({ client }) =>
        client.query(
          `INSERT INTO public.subscriptions (
             id, user_id, plan_id, plan_price_id, billing_model, status, currency,
             auto_renew_authorized, recurring_consent_at, current_period_start, current_period_end
           )
           VALUES ($1, $2, $3, $4, 'RECURRING', 'ACTIVE', 'USD', TRUE, NULL, NOW(), NOW() + INTERVAL '30 days')`,
          [uuidv7(), userAId, proPlanId, proRecurringUsdPriceId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23514' });
  });

  it('04. enforces single live subscription per user and supports clean SUPERSEDED plan upgrade continuity (HIGH-03)', async () => {
    const sub1Id = uuidv7();
    const sub2Id = uuidv7();

    await withTenantContext(pool, userAId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.subscriptions (
           id, user_id, plan_id, plan_price_id, billing_model, status, currency,
           auto_renew_authorized, current_period_start, current_period_end
         )
         VALUES ($1, $2, $3, $4, 'FIXED_DURATION', 'ACTIVE', 'USD', FALSE, NOW(), NOW() + INTERVAL '30 days')`,
        [sub1Id, userAId, basicPlanId, basicFixedUsdPriceId],
      );
    });

    await expect(
      withTenantContext(pool, userAId, ({ client }) =>
        client.query(
          `INSERT INTO public.subscriptions (
             id, user_id, plan_id, plan_price_id, billing_model, status, currency,
             auto_renew_authorized, recurring_consent_at, current_period_start, current_period_end
           )
           VALUES ($1, $2, $3, $4, 'RECURRING', 'ACTIVE', 'USD', TRUE, NOW(), NOW(), NOW() + INTERVAL '30 days')`,
          [uuidv7(), userAId, proPlanId, proRecurringUsdPriceId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23505' });

    await withTenantContext(pool, userAId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.subscriptions (
           id, user_id, plan_id, plan_price_id, billing_model, status, currency,
           payment_provider_id, provider_subscription_ref,
           auto_renew_authorized, recurring_consent_at, current_period_start, current_period_end
         )
         VALUES ($1, $2, $3, $4, 'RECURRING', 'PENDING', 'USD', $5, 'sub_stripe_001', TRUE, NOW(), NOW(), NOW() + INTERVAL '45 days')`,
        [sub2Id, userAId, proPlanId, proRecurringUsdPriceId, stripeProviderId],
      );

      await client.query(
        `UPDATE public.subscriptions
            SET status = 'SUPERSEDED',
                superseded_by_subscription_id = $2
          WHERE id = $1`,
        [sub1Id, sub2Id],
      );

      await client.query(
        `UPDATE public.subscriptions SET status = 'ACTIVE' WHERE id = $1`,
        [sub2Id],
      );
    });
  });

  it('05. enforces exact BIGINT order math, composite tenant FKs, and payment/webhook idempotency', async () => {
    const bobOrderId = uuidv7();
    const bobTxId = uuidv7();

    await expect(
      withTenantContext(pool, userBId, ({ client }) =>
        client.query(
          `INSERT INTO public.orders (
             id, user_id, plan_id, plan_price_id, payment_provider_id,
             order_number, order_type, idempotency_key, billing_model, currency,
             subtotal_minor, discount_minor, tax_minor, total_amount_minor, expires_at
           )
           VALUES ($1, $2, $3, $4, $5, 'ORD-BAD-MATH', 'INITIAL_CHECKOUT', 'idem-bad', 'FIXED_DURATION', 'USD',
                   5000, 500, 0, 5000, NOW() + INTERVAL '1 hour')`,
          [uuidv7(), userBId, basicPlanId, basicFixedUsdPriceId, stripeProviderId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23514' });

    await withTenantContext(pool, userBId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.orders (
           id, user_id, plan_id, plan_price_id, payment_provider_id,
           order_number, order_type, idempotency_key, billing_model, currency,
           subtotal_minor, discount_minor, tax_minor, total_amount_minor, expires_at, status
         )
         VALUES ($1, $2, $3, $4, $5, 'ORD-2026-0001', 'INITIAL_CHECKOUT', 'bob-checkout-1', 'FIXED_DURATION', 'USD',
                 5000, 0, 0, 5000, NOW() + INTERVAL '1 hour', 'PAID')`,
        [bobOrderId, userBId, basicPlanId, basicFixedUsdPriceId, stripeProviderId],
      );

      await client.query(
        `INSERT INTO public.payment_transactions (
           id, order_id, user_id, payment_provider_id, provider_code,
           provider_transaction_id, idempotency_key, currency, amount_minor, status, paid_at
         )
         VALUES ($1, $2, $3, $4, 'STRIPE', 'pi_stripe_bob_001', 'bob-pay-1', 'USD', 5000, 'SUCCEEDED', NOW())`,
        [bobTxId, bobOrderId, userBId, stripeProviderId],
      );
    });

    // Duplicate provider_transaction_id rejected (23505)
    await expect(
      withTenantContext(pool, userBId, ({ client }) =>
        client.query(
          `INSERT INTO public.payment_transactions (
             id, order_id, user_id, payment_provider_id, provider_code,
             provider_transaction_id, idempotency_key, currency, amount_minor, status
           )
           VALUES ($1, $2, $3, $4, 'STRIPE', 'pi_stripe_bob_001', 'bob-pay-dup', 'USD', 5000, 'SUCCEEDED')`,
          [uuidv7(), bobOrderId, userBId, stripeProviderId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23505' });

    // Cross-tenant composite FK violation: Alice cannot link Bob's order_id (23503)
    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(
          `INSERT INTO public.payment_transactions (
             id, order_id, user_id, payment_provider_id, provider_code,
             provider_transaction_id, idempotency_key, currency, amount_minor, status
           )
           VALUES ($1, $2, $3, $4, 'STRIPE', 'pi_cross_tenant_bad', 'cross-1', 'USD', 5000, 'PENDING')`,
          [uuidv7(), bobOrderId, userAId, stripeProviderId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23503' });

    const payloadSha = crypto.createHash('sha256').update('evt_001').digest('hex');
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const wh = await client.query<{ payload_redacted: Record<string, unknown> }>(
        `INSERT INTO public.payment_webhook_events (
           id, payment_provider_id, provider_code, provider_event_id,
           payment_transaction_id, order_id, event_type, signature_verified,
           processing_status, payload_redacted, payload_sha256
         )
         VALUES ($1, $2, 'STRIPE', 'evt_stripe_001', $3, $4, 'checkout.session.completed', TRUE, 'SUCCEEDED',
                 '{"api_key":"sk_live_should_be_scrubbed","ok":true}'::jsonb, $5)
         RETURNING payload_redacted`,
        [uuidv7(), stripeProviderId, bobTxId, bobOrderId, payloadSha],
      );
      expect(wh.rows[0]!.payload_redacted.api_key).toBe('[REDACTED_BY_DB_GUARD]');
    });

    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(
          `INSERT INTO public.payment_webhook_events (
             id, payment_provider_id, provider_code, provider_event_id,
             event_type, signature_verified, payload_sha256
           )
           VALUES ($1, $2, 'STRIPE', 'evt_stripe_001', 'checkout.session.completed', TRUE, $3)`,
          [uuidv7(), stripeProviderId, payloadSha],
        ),
      ),
    ).rejects.toMatchObject({ code: '23505' });
  });

  it('06. enforces 15% affiliate time-extension ledger EARNED/CLAWED_BACK uniqueness and append-only immutability (HIGH-02)', async () => {
    let bobOrderId = '';
    let bobTxId = '';
    const bobRefundId = uuidv7();

    await withTenantContext(pool, userBId, async ({ client }) => {
      const o = await client.query<{ id: string }>(
        `SELECT id FROM public.orders WHERE order_number = 'ORD-2026-0001'`,
      );
      const t = await client.query<{ id: string }>(
        `SELECT id FROM public.payment_transactions WHERE provider_transaction_id = 'pi_stripe_bob_001'`,
      );
      bobOrderId = o.rows[0]!.id;
      bobTxId = t.rows[0]!.id;
    });

    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `INSERT INTO public.affiliate_credit_events (
           id, user_id, referred_user_id, source_order_id, source_payment_transaction_id,
           event_type, delta_base_seconds, balance_after_base_seconds
         )
         VALUES ($1, $2, $3, $4, $5, 'EARNED', 388800, 388800)`,
        [uuidv7(), userAId, userBId, bobOrderId, bobTxId],
      );
    });

    // Duplicate EARNED credit for the same transaction rejected (23505)
    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(
          `INSERT INTO public.affiliate_credit_events (
             id, user_id, referred_user_id, source_order_id, source_payment_transaction_id,
             event_type, delta_base_seconds, balance_after_base_seconds
           )
           VALUES ($1, $2, $3, $4, $5, 'EARNED', 388800, 777600)`,
          [uuidv7(), userAId, userBId, bobOrderId, bobTxId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23505' });

    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `INSERT INTO public.payment_refunds (
           id, payment_transaction_id, user_id, approved_by_user_id, provider_code,
           idempotency_key, currency, amount_minor, reason, status, affiliate_seconds_clawed_back
         )
         VALUES ($1, $2, $3, $4, 'STRIPE', 'refund-bob-1', 'USD', 5000, 'Customer refund', 'SUCCEEDED', 388800)`,
        [bobRefundId, bobTxId, userBId, adminUserId],
      );

      await client.query(
        `INSERT INTO public.affiliate_credit_events (
           id, user_id, referred_user_id, source_payment_refund_id,
           event_type, delta_base_seconds, balance_after_base_seconds
         )
         VALUES ($1, $2, $3, $4, 'CLAWED_BACK', -388800, 0)`,
        [uuidv7(), userAId, userBId, bobRefundId],
      );
    });

    await expect(
      withPrivilegedContext(pool, 'SYSTEM', null, ({ client }) =>
        client.query(`DELETE FROM public.affiliate_credit_events WHERE user_id = $1`, [userAId]),
      ),
    ).rejects.toThrow();
  });

  it('07. prevents concurrent Promise.all device activation quota races via FOR UPDATE trigger', async () => {
    const licenseId = uuidv7();
    const deviceIds = [uuidv7(), uuidv7(), uuidv7(), uuidv7()];

    await withTenantContext(pool, userAId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.licenses (
           id, user_id, license_code, is_primary, status, max_devices, expires_at
         )
         VALUES ($1, $2, 'APEX-ALICE-0001', TRUE, 'ACTIVE', 1, NOW() + INTERVAL '30 days')`,
        [licenseId, userAId],
      );

      for (let i = 0; i < deviceIds.length; i += 1) {
        const fp = crypto.createHash('sha256').update(`pubkey-alice-${i}`).digest('hex');
        const hwid = crypto.createHash('sha256').update(`hwid-alice-${i}`).digest('hex');
        await client.query(
          `INSERT INTO public.devices (
             id, user_id, device_label, public_key_pem, public_key_fingerprint, hwid_signal_hash, os_version
           )
           VALUES ($1, $2, $3, '-----BEGIN PUBLIC KEY-----TEST-----END PUBLIC KEY-----', $4, $5, 'Windows 11 23H2')`,
          [deviceIds[i], userAId, `Alice-VPS-${i}`, fp, hwid],
        );
      }
    });

    const outcomes = await Promise.allSettled(
      deviceIds.map((devId) =>
        withTenantContext(pool, userAId, ({ client }) =>
          client.query(
            `INSERT INTO public.license_activations (id, license_id, device_id, user_id, status)
             VALUES ($1, $2, $3, $4, 'ACTIVE')`,
            [uuidv7(), licenseId, devId, userAId],
          ),
        ),
      ),
    );

    expect(outcomes.filter((o) => o.status === 'fulfilled').length).toBe(1);
    expect(outcomes.filter((o) => o.status === 'rejected').length).toBe(3);

    await withTenantContext(pool, userAId, async ({ client }) => {
      const cnt = await client.query<{ c: string }>(
        `SELECT COUNT(*)::TEXT AS c FROM public.license_activations WHERE license_id = $1 AND status = 'ACTIVE'`,
        [licenseId],
      );
      expect(cnt.rows[0]!.c).toBe('1');
    });
  });

  it('08. verifies zero MT5 password column and PostgreSQL 16 column-targeted composite ON DELETE SET NULL (<col>) (HIGH-01)', async () => {
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const cols = await client.query<{ column_name: string }>(
        `SELECT column_name FROM information_schema.columns
          WHERE table_schema = 'public' AND table_name = 'mt5_accounts'`,
      );
      const colNames = cols.rows.map((r) => r.column_name.toLowerCase());
      expect(colNames.some((c) => c.includes('password') || c.includes('secret'))).toBe(false);
    });

    const tempActivationId = uuidv7();
    const keepAgentId = uuidv7();
    const tempAgentId = uuidv7();
    const mt5AccountId = uuidv7();

    await withTenantContext(pool, userAId, async ({ client }) => {
      const licRes = await client.query<{ id: string }>(
        `SELECT id FROM public.licenses WHERE user_id = $1 LIMIT 1`,
        [userAId],
      );
      const licenseId = licRes.rows[0]!.id;
      await client.query(`UPDATE public.licenses SET max_devices = 2 WHERE id = $1`, [licenseId]);

      const devRes = await client.query<{ id: string }>(
        `SELECT id FROM public.devices WHERE user_id = $1 ORDER BY created_at ASC LIMIT 2`,
        [userAId],
      );
      const activeDeviceId = devRes.rows[0]!.id;
      const secondDeviceId = devRes.rows[1]!.id;

      await client.query(
        `INSERT INTO public.license_activations (id, license_id, device_id, user_id, status)
         VALUES ($1, $2, $3, $4, 'DEACTIVATED')`,
        [tempActivationId, licenseId, secondDeviceId, userAId],
      );

      await client.query(
        `INSERT INTO public.agents (id, user_id, device_id, license_activation_id, agent_instance_key, agent_version, status)
         VALUES ($1, $2, $3, $4, 'primary', '2.7.0', 'ONLINE'),
                ($5, $2, $6, NULL, 'temp', '2.7.0', 'OFFLINE')`,
        [keepAgentId, userAId, activeDeviceId, tempActivationId, tempAgentId, secondDeviceId],
      );

      await client.query(
        `INSERT INTO public.mt5_accounts (
           id, user_id, agent_id, device_id, license_id,
           mt5_login, broker_name, broker_server, account_mode, status
         )
         VALUES ($1, $2, $3, $4, $5, '88990011', 'Exness', 'Exness-MT5Real9', 'REAL', 'ACTIVE')`,
        [mt5AccountId, userAId, tempAgentId, activeDeviceId, licenseId],
      );

      await client.query(`DELETE FROM public.license_activations WHERE id = $1`, [tempActivationId]);
      const agentCheck = await client.query<{
        user_id: string;
        license_activation_id: string | null;
      }>(`SELECT user_id, license_activation_id FROM public.agents WHERE id = $1`, [keepAgentId]);
      expect(agentCheck.rows[0]!.user_id).toBe(userAId);
      expect(agentCheck.rows[0]!.license_activation_id).toBeNull();

      await client.query(`DELETE FROM public.agents WHERE id = $1`, [tempAgentId]);
      const mt5Check = await client.query<{ user_id: string; agent_id: string | null }>(
        `SELECT user_id, agent_id FROM public.mt5_accounts WHERE id = $1`,
        [mt5AccountId],
      );
      expect(mt5Check.rows[0]!.user_id).toBe(userAId);
      expect(mt5Check.rows[0]!.agent_id).toBeNull();

      await client.query(`UPDATE public.mt5_accounts SET agent_id = $2 WHERE id = $1`, [
        mt5AccountId,
        keepAgentId,
      ]);
    });
  });

  it('09. enforces execution_jobs idempotency, recursive JSONB secret redaction, and 11-state UNKNOWN reconciliation FSM', async () => {
    const jobId = uuidv7();
    let agentId = '';
    let deviceId = '';
    let mt5AccountId = '';

    await withTenantContext(pool, userAId, async ({ client }) => {
      const m = await client.query<{ id: string; agent_id: string; device_id: string }>(
        `SELECT id, agent_id, device_id FROM public.mt5_accounts WHERE user_id = $1 LIMIT 1`,
        [userAId],
      );
      mt5AccountId = m.rows[0]!.id;
      agentId = m.rows[0]!.agent_id;
      deviceId = m.rows[0]!.device_id;

      const jobInsert = await client.query<{ payload: Record<string, unknown> }>(
        `INSERT INTO public.execution_jobs (
           id, user_id, agent_id, device_id, mt5_account_id,
           idempotency_key, job_type, payload, status, expires_at
         )
         VALUES (
           $1, $2, $3, $4, $5,
           'job-kill-switch-1', 'KILL_SWITCH_FLATTEN_BOT',
           '{"scope":"BOT_POSITIONS_ONLY","mt5_password":"LEAKED_SECRET_123","nested":{"api_key":"abc"}}'::jsonb,
           'CREATED', NOW() + INTERVAL '5 minutes'
         )
         RETURNING payload`,
        [jobId, userAId, agentId, deviceId, mt5AccountId],
      );
      expect(jobInsert.rows[0]!.payload.mt5_password).toBe('[REDACTED_BY_DB_GUARD]');
      expect((jobInsert.rows[0]!.payload.nested as Record<string, unknown>).api_key).toBe(
        '[REDACTED_BY_DB_GUARD]',
      );
    });

    // Duplicate idempotency_key rejected (23505)
    await expect(
      withTenantContext(pool, userAId, ({ client }) =>
        client.query(
          `INSERT INTO public.execution_jobs (
             id, user_id, agent_id, device_id, mt5_account_id,
             idempotency_key, job_type, status, expires_at
           )
           VALUES ($1, $2, $3, $4, $5, 'job-kill-switch-1', 'STOP_AUTO_TRADE', 'CREATED', NOW() + INTERVAL '5 minutes')`,
          [uuidv7(), userAId, agentId, deviceId, mt5AccountId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23505' });

    await withTenantContext(pool, userAId, async ({ client }) => {
      for (const nextState of [
        'QUEUED',
        'DELIVERED',
        'ACKNOWLEDGED',
        'VALIDATING',
        'EXECUTING',
        'UNKNOWN',
      ]) {
        await client.query(`UPDATE public.execution_jobs SET status = $2 WHERE id = $1`, [
          jobId,
          nextState,
        ]);
      }

      const unknownRow = await client.query<{
        reconciliation_required: boolean;
        attempt_count: number;
      }>(
        `SELECT reconciliation_required, attempt_count FROM public.execution_jobs WHERE id = $1`,
        [jobId],
      );
      expect(unknownRow.rows[0]!.reconciliation_required).toBe(true);
      expect(unknownRow.rows[0]!.attempt_count).toBe(1);
    });

    // UNKNOWN -> EXECUTING without reconciliation MUST be blocked!
    await expect(
      withTenantContext(pool, userAId, ({ client }) =>
        client.query(`UPDATE public.execution_jobs SET status = 'EXECUTING' WHERE id = $1`, [jobId]),
      ),
    ).rejects.toThrow(/INVALID_JOB_STATE_TRANSITION/);

    await withTenantContext(pool, userAId, async ({ client }) => {
      const done = await client.query<{
        reconciliation_required: boolean;
        reconciled_at: Date | null;
        completed_at: Date | null;
      }>(
        `UPDATE public.execution_jobs
            SET status = 'SUCCEEDED',
                result_summary = '{"closed_bot_positions":2}'::jsonb
          WHERE id = $1
          RETURNING reconciliation_required, reconciled_at, completed_at`,
        [jobId],
      );
      expect(done.rows[0]!.reconciliation_required).toBe(false);
      expect(done.rows[0]!.reconciled_at).not.toBeNull();
      expect(done.rows[0]!.completed_at).not.toBeNull();
    });

    await expect(
      withTenantContext(pool, userAId, ({ client }) =>
        client.query(`UPDATE public.execution_jobs SET status = 'QUEUED' WHERE id = $1`, [jobId]),
      ),
    ).rejects.toThrow(/INVALID_JOB_STATE_TRANSITION/);
  });

  it('10. preserves global SHA-256 audit_logs hash-chain integrity across 12 concurrent multi-tenant writes under FORCE RLS (CRIT-01)', async () => {
    const tasks = Array.from({ length: 12 }, (_, idx) => {
      if (idx % 3 === 0) {
        return withTenantContext(pool, userAId, ({ client }) =>
          appendAuditLog(client, {
            actorUserId: userAId,
            actorRole: 'USER',
            tenantUserId: userAId,
            action: `USER_A_CONCURRENT_ACTION_${idx}`,
            targetType: 'mt5_account',
            targetId: `acc-${idx}`,
            afterState: { ok: true, password: 'must_be_redacted_before_hash' },
            requestId: `req-a-${idx}`,
          }),
        );
      }
      if (idx % 3 === 1) {
        return withTenantContext(pool, userBId, ({ client }) =>
          appendAuditLog(client, {
            actorUserId: userBId,
            actorRole: 'USER',
            tenantUserId: userBId,
            action: `USER_B_CONCURRENT_ACTION_${idx}`,
            targetType: 'subscription',
            targetId: `sub-${idx}`,
            requestId: `req-b-${idx}`,
          }),
        );
      }
      return withPrivilegedContext(pool, 'ADMIN', adminUserId, async ({ client }) => {
        const auditRow = await appendAuditLog(client, {
          actorUserId: adminUserId,
          actorRole: 'ADMIN',
          tenantUserId: userAId,
          action: `ADMIN_AUDIT_ACTION_${idx}`,
          targetType: 'user',
          targetId: userAId,
          reason: 'Routine compliance check',
          requestId: `req-adm-${idx}`,
        });
        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id, justification
           )
           VALUES ($1, $2, $3, 'ADMIN', $4, 'COMPLIANCE', 'REVIEW_ACCOUNT', 'user', $5, 'Verified compliance check')`,
          [uuidv7(), auditRow.id, adminUserId, userAId, userAId],
        );
        return auditRow;
      });
    });

    const rows = await Promise.all(tasks);
    expect(rows.length).toBe(12);
    expect(rows[0]!.after_state?.password).toBe('[REDACTED_BY_DB_GUARD]');

    const chainCheck = await verifyAuditHashChain(pool);
    expect(chainCheck).toEqual({
      valid: true,
      totalEntries: 12,
      brokenAtSeqNo: null,
      reason: null,
    });
  });

  it('11. enforces strict cross-tenant RLS isolation, blocks user_roles self-escalation, and validates app_lookup_definer resolvers (HIGH-04)', async () => {
    await withTenantContext(pool, userBId, async ({ client }) => {
      const usersVisible = await client.query<{ id: string }>(`SELECT id FROM public.users`);
      expect(usersVisible.rows).toEqual([{ id: userBId }]);

      const aliceSubs = await client.query(
        `SELECT id FROM public.subscriptions WHERE user_id = $1`,
        [userAId],
      );
      expect(aliceSubs.rowCount).toBe(0);

      const aliceMt5 = await client.query(`SELECT id FROM public.mt5_accounts`);
      expect(aliceMt5.rowCount).toBe(0);

      const aliceJobs = await client.query(`SELECT id FROM public.execution_jobs`);
      expect(aliceJobs.rowCount).toBe(0);

      const aliceAff = await client.query(`SELECT id FROM public.affiliate_credit_events`);
      expect(aliceAff.rowCount).toBe(0);

      const webhooks = await client.query(`SELECT id FROM public.payment_webhook_events`);
      expect(webhooks.rowCount).toBe(0);

      const adminActs = await client.query(`SELECT id FROM public.admin_actions`);
      expect(adminActs.rowCount).toBe(0);

      const bobAudits = await client.query<{ tenant_user_id: string }>(
        `SELECT tenant_user_id FROM public.audit_logs`,
      );
      expect(bobAudits.rowCount).toBe(4);
      expect(bobAudits.rows.every((r) => r.tenant_user_id === userBId)).toBe(true);
    });

    await expect(
      withTenantContext(pool, userBId, async ({ client }) => {
        const sa = await client.query<{ id: string }>(
          `SELECT id FROM public.roles WHERE code = 'SUPER_ADMIN'`,
        );
        await client.query(
          `INSERT INTO public.user_roles (id, user_id, role_id) VALUES ($1, $2, $3)`,
          [uuidv7(), userBId, sa.rows[0]!.id],
        );
      }),
    ).rejects.toMatchObject({ code: '42501' });

    await expect(
      withTenantContext(pool, userBId, ({ client }) =>
        client.query(
          `INSERT INTO public.notifications (id, user_id, channel, template_code, idempotency_key, recipient)
           VALUES ($1, $2, 'EMAIL', 'SPOOF', 'spoof-1', 'alice@aurafx.vn')`,
          [uuidv7(), userAId],
        ),
      ),
    ).rejects.toMatchObject({ code: '42501' });

    await withLookupBootstrapContext(pool, async ({ client }) => {
      const directUsers = await client.query(`SELECT id, password_hash FROM public.users`);
      expect(directUsers.rowCount).toBe(0);

      const loginResolved = await client.query<{ user_id: string; status: string }>(
        `SELECT * FROM public.fn_resolve_user_for_login('  ALICE@aurafx.vn ')`,
      );
      expect(loginResolved.rows).toEqual([{ user_id: userAId, status: 'ACTIVE' }]);

      const refResolved = await client.query<{ fn_resolve_referrer_by_code: string }>(
        `SELECT public.fn_resolve_referrer_by_code('alice15')`,
      );
      expect(refResolved.rows[0]!.fn_resolve_referrer_by_code).toBe(userAId);

      const orderResolved = await client.query<{ user_id: string }>(
        `SELECT * FROM public.fn_resolve_order_tenant(NULL, 'ORD-2026-0001', NULL)`,
      );
      expect(orderResolved.rows[0]!.user_id).toBe(userBId);
    });
  });

  it('12. rejects invalid subscription period date ordering (current_period_end <= current_period_start)', async () => {
    await expect(
      withTenantContext(pool, userBId, ({ client }) =>
        client.query(
          `INSERT INTO public.subscriptions (
             id, user_id, plan_id, plan_price_id, billing_model, status, currency,
             auto_renew_authorized, current_period_start, current_period_end
           )
           VALUES ($1, $2, $3, $4, 'FIXED_DURATION', 'PENDING', 'USD', FALSE, NOW(), NOW() - INTERVAL '1 minute')`,
          [uuidv7(), userBId, basicPlanId, basicFixedUsdPriceId],
        ),
      ),
    ).rejects.toMatchObject({ code: '23514' });
  });

  it('13. executes desktop_auth_handoffs create -> complete -> consume lifecycle safely via app_lookup_definer', async () => {
    const handoffId = uuidv7();
    const codeHash = crypto.createHash('sha256').update('handoff-secret-code-1').digest('hex');
    const hwidHash = crypto.createHash('sha256').update('desktop-hwid-1').digest('hex');

    await withLookupBootstrapContext(pool, async ({ client }) => {
      await client.query(
        `SELECT public.fn_create_desktop_handoff($1, $2, $3, 'GOOGLE', FALSE, NOW() + INTERVAL '5 minutes')`,
        [handoffId, codeHash, hwidHash],
      );

      // Polling before web completion returns PENDING with NULL user
      const pending = await client.query<{ status: string; completed_user_id: string | null }>(
        `SELECT * FROM public.fn_consume_desktop_handoff($1, $2)`,
        [codeHash, hwidHash],
      );
      expect(pending.rows[0]).toMatchObject({ status: 'PENDING', completed_user_id: null });
    });

    // Authenticated user completes browser handoff
    await withTenantContext(pool, userAId, async ({ client }) => {
      const ok = await client.query<{ fn_complete_desktop_handoff: boolean }>(
        `SELECT public.fn_complete_desktop_handoff($1, $2)`,
        [codeHash, userAId],
      );
      expect(ok.rows[0]!.fn_complete_desktop_handoff).toBe(true);
    });

    // Desktop agent consumes once; second replay poll sees CONSUMED with NULL user
    await withLookupBootstrapContext(pool, async ({ client }) => {
      const firstConsume = await client.query<{
        status: string;
        completed_user_id: string | null;
      }>(`SELECT * FROM public.fn_consume_desktop_handoff($1, $2)`, [codeHash, hwidHash]);
      expect(firstConsume.rows[0]).toMatchObject({
        status: 'CONSUMED',
        completed_user_id: userAId,
      });

      const replayConsume = await client.query<{
        status: string;
        completed_user_id: string | null;
      }>(`SELECT * FROM public.fn_consume_desktop_handoff($1, $2)`, [codeHash, hwidHash]);
      expect(replayConsume.rows[0]).toMatchObject({
        status: 'CONSUMED',
        completed_user_id: null,
      });
    });
  });

  it('14. executes typed Drizzle ORM queries cleanly inside tenant RLS transactions', async () => {
    await withTenantContext(pool, userAId, async ({ db }) => {
      const visibleUsers = await db.query.users.findMany();
      expect(visibleUsers.length).toBe(1);
      expect(visibleUsers[0]!.id).toBe(userAId);

      const visibleAccounts = await db.query.mt5Accounts.findMany();
      expect(visibleAccounts.length).toBe(1);
      expect(visibleAccounts[0]!.mt5Login).toBe('88990011');
    });
  });

  it('15. blocks cross-tenant and unauthenticated fn_complete_desktop_handoff account-binding attempts (HIGH-T03-01)', async () => {
    const handoffId = uuidv7();
    const codeHash = crypto.createHash('sha256').update('handoff-victim-protection').digest('hex');
    const hwidHash = crypto.createHash('sha256').update('desktop-hwid-victim').digest('hex');

    await withLookupBootstrapContext(pool, async ({ client }) => {
      await client.query(
        `SELECT public.fn_create_desktop_handoff($1, $2, $3, 'GOOGLE', FALSE, NOW() + INTERVAL '5 minutes')`,
        [handoffId, codeHash, hwidHash],
      );

      // Empty-string arguments to lookup resolvers must safely return 0 rows
      const emptyOrder = await client.query(
        `SELECT * FROM public.fn_resolve_order_tenant(NULL, '   ', '')`,
      );
      expect(emptyOrder.rowCount).toBe(0);

      const emptyDevice = await client.query(
        `SELECT * FROM public.fn_resolve_device_tenant(NULL, '   ')`,
      );
      expect(emptyDevice.rowCount).toBe(0);
    });

    // Unauthenticated PUBLIC_BOOTSTRAP attempting to bind Alice's user_id MUST fail with TENANT_ISOLATION_VIOLATION (42501)
    await expect(
      withLookupBootstrapContext(pool, ({ client }) =>
        client.query(`SELECT public.fn_complete_desktop_handoff($1, $2)`, [codeHash, userAId]),
      ),
    ).rejects.toThrow(/TENANT_ISOLATION_VIOLATION/);

    // Bob (User B) attempting to bind Alice's user_id (User A) to Bob's handoff MUST fail with TENANT_ISOLATION_VIOLATION (42501)
    await expect(
      withTenantContext(pool, userBId, ({ client }) =>
        client.query(`SELECT public.fn_complete_desktop_handoff($1, $2)`, [codeHash, userAId]),
      ),
    ).rejects.toThrow(/TENANT_ISOLATION_VIOLATION/);
  });

  it('16. verifies canonical config.py strategy seed parity, SEPAY_VIETQR, QUARANTINED_MISMATCH, and PENDING_MANUAL_SETTLEMENT (HIGH-T03-02)', async () => {
    await withLookupBootstrapContext(pool, async ({ client }) => {
      const sepay = await client.query<{ code: string }>(
        `SELECT code FROM public.payment_providers WHERE code = 'SEPAY_VIETQR'`,
      );
      expect(sepay.rowCount).toBe(1);

      const features = await client.query<{ code: string }>(
        `SELECT code FROM public.entitlement_features ORDER BY code ASC`,
      );
      expect(features.rowCount).toBe(17);

      const proStrategies = await client.query<{ json_value: string[] }>(
        `SELECT e.json_value
           FROM public.entitlements e
           JOIN public.plans p ON p.id = e.plan_id
           JOIN public.entitlement_features ef ON ef.id = e.feature_id
          WHERE p.code = 'PRO' AND ef.code = 'allowed_strategies'`,
      );
      expect(proStrategies.rows[0]!.json_value).toEqual([
        'AI_SUPER_SYNTHESIS',
        'TREND_PULLBACK_EMA',
        'SCALP_EMA_RIBBON_M5',
        'TURBO_MULTI_WAVE_SCALPER',
        'VOLATILITY_BREAKOUT',
        'MICRO_BREAKOUT_M1_M5',
        'BB_RSI_SNIPER_SCALP',
      ]);
    });

    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      // QUARANTINED_MISMATCH webhook status accepted
      const sha = crypto.createHash('sha256').update('evt_mismatch').digest('hex');
      await client.query(
        `INSERT INTO public.payment_webhook_events (
           id, payment_provider_id, provider_code, provider_event_id,
           event_type, signature_verified, processing_status, payload_sha256
         )
         VALUES ($1, $2, 'STRIPE', 'evt_mismatch_001', 'payment_intent.succeeded', TRUE, 'QUARANTINED_MISMATCH', $3)`,
        [uuidv7(), stripeProviderId, sha],
      );

      // PENDING_MANUAL_SETTLEMENT refund status accepted
      const txRes = await client.query<{ id: string }>(
        `SELECT id FROM public.payment_transactions WHERE user_id = $1 LIMIT 1`,
        [userBId],
      );
      await client.query(
        `INSERT INTO public.payment_refunds (
           id, payment_transaction_id, user_id, approved_by_user_id, provider_code,
           provider_refund_id, idempotency_key, currency, amount_minor, reason, status
         )
         VALUES ($1, $2, $3, $4, 'SEPAY_VIETQR', 'manual_ref_001', 'refund-manual-1', 'USD', 1000, 'Manual bank refund', 'PENDING_MANUAL_SETTLEMENT')`,
        [uuidv7(), txRes.rows[0]!.id, userBId, adminUserId],
      );
    });
  });

  it('17. authenticates ip_address, user_agent, and pipe-containing fields in fn_compute_audit_entry_hash (HIGH-T03-03)', async () => {
    const row = await withTenantContext(pool, userAId, ({ client }) =>
      appendAuditLog(client, {
        actorUserId: userAId,
        actorRole: 'USER',
        tenantUserId: userAId,
        action: 'LOGIN_SUCCESS',
        targetType: 'session',
        targetId: 'sess|pipe|test',
        reason: 'Reason with | pipes | and "quotes"',
        ipAddress: '203.0.113.42',
        userAgent: 'Mozilla/5.0 | PipeAgent/1.0',
        requestId: 'req-forensic-1',
      }),
    );

    const chainAfter = await verifyAuditHashChain(pool);
    expect(chainAfter.valid).toBe(true);
    expect(chainAfter.totalEntries).toBe(13);

    // Changing ip_address or user_agent in hash computation MUST produce a different SHA-256 digest
    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const cmp = await client.query<{ original_hash: string; spoofed_ip_hash: string }>(
        `SELECT
           btrim(a.entry_hash) AS original_hash,
           btrim(
             public.fn_compute_audit_entry_hash(
               a.seq_no, a.id, a.actor_user_id, a.actor_role, a.tenant_user_id,
               a.action, a.target_type, a.target_id, a.reason,
               a.before_state, a.after_state, a.metadata,
               '198.51.100.99', a.user_agent, a.request_id, a.created_at, a.prev_hash
             )
           ) AS spoofed_ip_hash
         FROM public.audit_logs a
         WHERE a.id = $1`,
        [row.id],
      );
      expect(cmp.rows[0]!.original_hash).not.toBe(cmp.rows[0]!.spoofed_ip_hash);
    });
  });
});
