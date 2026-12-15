import crypto from 'node:crypto';
import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { enqueueNotification } from '../../common/mail_outbox.ts';
import { appendAuditLog } from '../../db/audit.ts';
import {
  type PrivilegedActorRole,
  withLookupBootstrapContext,
  withPrivilegedContext,
  withTenantContext,
} from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import { AffiliateService } from '../affiliate/affiliate.service.ts';
import {
  type CompiledEntitlementSnapshot,
  recompileEntitlementsAndLicenseInsideTx,
} from '../entitlements/entitlement.service.ts';
import type {
  PaymentProviderCode,
  SupportedCurrency,
  VerifiedWebhookEvent,
} from '../payments/adapter.interface.ts';
import { PaymentProviderRegistry } from '../payments/adapters.ts';

function generateOrderNumber(): string {
  const datePart = new Date().toISOString().slice(0, 10).replace(/-/g, '');
  const rand = crypto.randomBytes(6).toString('hex').toUpperCase();
  return `ORD-${datePart}-${rand}`;
}

function generateInvoiceNumber(): string {
  const datePart = new Date().toISOString().slice(0, 10).replace(/-/g, '');
  const rand = crypto.randomBytes(6).toString('hex').toUpperCase();
  return `INV-${datePart}-${rand}`;
}

function validateRedirectUrlAgainstAllowlist(
  rawUrl: string,
  allowedOrigins: Set<string>,
  fieldName: string,
): string {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new AppError(400, 'INVALID_REDIRECT_URL', `Invalid ${fieldName} URL.`);
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new AppError(400, 'INVALID_REDIRECT_SCHEME', `${fieldName} must use http or https.`);
  }
  if (allowedOrigins.size > 0 && !allowedOrigins.has(parsed.origin)) {
    throw new AppError(
      400,
      'INVALID_REDIRECT_ORIGIN',
      `${fieldName} origin is not in the permitted frontend origins list.`,
    );
  }
  return parsed.toString();
}

export interface CheckoutRequestInput {
  skuCode: string;
  providerCode: PaymentProviderCode;
  idempotencyKey: string;
  billingCountry?: string;
  recurringConsent?: boolean;
  successRedirectUrl?: string;
  cancelRedirectUrl?: string;
}

export interface RequestActorMeta {
  ipAddress: string;
  userAgent: string;
  requestId: string;
}

export class BillingService {
  private readonly pool: pg.Pool;
  public readonly providers: PaymentProviderRegistry;
  public readonly affiliate: AffiliateService;
  private readonly allowedOrigins: Set<string>;

  constructor(
    pool: pg.Pool,
    options?: { providers?: PaymentProviderRegistry; allowedOrigins?: Set<string> },
  ) {
    this.pool = pool;
    this.providers = options?.providers ?? new PaymentProviderRegistry();
    this.affiliate = new AffiliateService(pool);
    this.allowedOrigins =
      options?.allowedOrigins ?? new Set(['http://localhost:5173', 'http://127.0.0.1:5173']);
  }

  public async listPublicCatalog(currency?: SupportedCurrency) {
    return withLookupBootstrapContext(this.pool, async ({ client }) => {
      const plansRes = await client.query<{
        id: string;
        code: string;
        name: string;
        description: string;
        tier_rank: number;
        tier_value_weight: number;
        is_trial_eligible: boolean;
        trial_days: number;
        grace_period_days: number;
      }>(
        `SELECT id, code, name, description, tier_rank, tier_value_weight,
                is_trial_eligible, trial_days, grace_period_days
           FROM public.plans
          WHERE status = 'ACTIVE'
          ORDER BY tier_rank ASC`,
      );

      const pricesRes = await client.query<{
        id: string;
        plan_id: string;
        sku_code: string;
        currency: SupportedCurrency;
        billing_model: string;
        interval_months: number;
        duration_days: number;
        bonus_days: number;
        amount_minor: string;
      }>(
        `SELECT id, plan_id, sku_code, currency, billing_model,
                interval_months, duration_days, bonus_days, amount_minor
           FROM public.plan_prices
          WHERE is_active = TRUE
            AND ($1::char(3) IS NULL OR currency = $1)
          ORDER BY currency ASC, billing_model ASC, interval_months ASC`,
        [currency ?? null],
      );

      const entRes = await client.query<{
        plan_id: string;
        code: string;
        value_type: string;
        bool_value: boolean | null;
        int_value: number | null;
        decimal_value: string | null;
        json_value: unknown;
        string_value: string | null;
      }>(
        `SELECT e.plan_id, ef.code, ef.value_type, e.bool_value, e.int_value,
                e.decimal_value, e.json_value, e.string_value
           FROM public.entitlements e
           JOIN public.entitlement_features ef ON ef.id = e.feature_id`,
      );

      const providersRes = await client.query<{
        code: string;
        display_name: string;
        supported_currencies: string[];
        supports_fixed_duration: boolean;
        supports_native_recurring: boolean;
        supports_programmatic_refund: boolean;
      }>(
        `SELECT code, display_name, supported_currencies, supports_fixed_duration,
                supports_native_recurring, supports_programmatic_refund
           FROM public.payment_providers
          WHERE is_enabled = TRUE
          ORDER BY code ASC`,
      );

      const plans = plansRes.rows.map((p) => {
        const features: Record<string, unknown> = {};
        for (const e of entRes.rows.filter((r) => r.plan_id === p.id)) {
          features[e.code] =
            e.value_type === 'BOOLEAN'
              ? Boolean(e.bool_value)
              : e.value_type === 'INTEGER'
                ? Number(e.int_value ?? 0)
                : e.value_type === 'DECIMAL'
                  ? e.decimal_value
                  : e.value_type === 'STRING'
                    ? e.string_value
                    : e.json_value;
        }
        return {
          id: p.id,
          code: p.code,
          name: p.name,
          description: p.description,
          tierRank: p.tier_rank,
          tierValueWeight: p.tier_value_weight,
          isTrialEligible: p.is_trial_eligible,
          trialDays: p.trial_days,
          gracePeriodDays: p.grace_period_days,
          entitlements: features,
          prices: pricesRes.rows
            .filter((pr) => pr.plan_id === p.id)
            .map((pr) => ({
              id: pr.id,
              skuCode: pr.sku_code,
              currency: pr.currency,
              billingModel: pr.billing_model,
              intervalMonths: pr.interval_months,
              durationDays: pr.duration_days,
              bonusDays: pr.bonus_days,
              amountMinor: Number(pr.amount_minor),
            })),
        };
      });

      const providers = providersRes.rows
        .filter((pr) => pr.code !== 'SANDBOX_SIM' || process.env.NODE_ENV !== 'production')
        .map((pr) => ({
          code: pr.code,
          displayName: pr.display_name,
          supportedCurrencies: pr.supported_currencies,
          supportsFixedDuration: pr.supports_fixed_duration,
          supportsNativeRecurring: pr.supports_native_recurring,
          supportsProgrammaticRefund: pr.supports_programmatic_refund,
        }));

      return { plans, paymentProviders: providers };
    });
  }

  public async activateFreeTrial(
    userId: string,
    meta: RequestActorMeta,
  ): Promise<{
    subscriptionId: string;
    planCode: 'FREE';
    expiresAt: string;
    entitlements: CompiledEntitlementSnapshot;
  }> {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [userId]);

      const priorSubs = await client.query<{ id: string }>(
        `SELECT id FROM public.subscriptions WHERE user_id = $1 LIMIT 1`,
        [userId],
      );
      if ((priorSubs.rowCount ?? 0) > 0) {
        throw new AppError(
          409,
          'TRIAL_NOT_ELIGIBLE',
          '7-day Free Trial is available only once on accounts without prior subscriptions.',
        );
      }

      const profRes = await client.query<{ preferred_currency: SupportedCurrency }>(
        `SELECT preferred_currency FROM public.user_profiles WHERE user_id = $1`,
        [userId],
      );
      const currency = profRes.rows[0]?.preferred_currency ?? 'VND';
      const trialSku = currency === 'USD' ? 'FREE_TRIAL_7D_USD' : 'FREE_TRIAL_7D_VND';

      const skuRes = await client.query<{
        price_id: string;
        plan_id: string;
        duration_days: number;
      }>(
        `SELECT pp.id AS price_id, p.id AS plan_id, pp.duration_days
           FROM public.plan_prices pp
           JOIN public.plans p ON p.id = pp.plan_id
          WHERE pp.sku_code = $1 AND pp.is_active = TRUE`,
        [trialSku],
      );
      const sku = skuRes.rows[0];
      if (!sku) {
        throw new AppError(500, 'TRIAL_SKU_MISSING', 'Free trial plan price is not seeded.');
      }

      const subId = uuidv7();
      const now = new Date();
      const periodEnd = new Date(now.getTime() + sku.duration_days * 86_400_000);

      await client.query(
        `INSERT INTO public.subscriptions (
           id, user_id, plan_id, plan_price_id, billing_model, status, currency,
           auto_renew_authorized, current_period_start, current_period_end
         )
         VALUES ($1, $2, $3, $4, 'TRIAL', 'ACTIVE', $5, FALSE, $6, $7)`,
        [subId, userId, sku.plan_id, sku.price_id, currency, now, periodEnd],
      );

      await client.query(
        `INSERT INTO public.subscription_events (
           id, subscription_id, user_id, event_type, from_status, to_status,
           period_end_before, period_end_after, metadata
         )
         VALUES ($1, $2, $3, 'TRIAL_ACTIVATED', NULL, 'ACTIVE', NULL, $4, '{"trialDays":7}'::jsonb)`,
        [uuidv7(), subId, userId, periodEnd],
      );

      const compiled = await recompileEntitlementsAndLicenseInsideTx(
        client,
        userId,
        'TRIAL_LICENSE_ISSUED',
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'SUBSCRIPTION_TRIAL_ACTIVATED',
        targetType: 'subscription',
        targetId: subId,
        afterState: { planCode: 'FREE', periodEnd: periodEnd.toISOString() },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        subscriptionId: subId,
        planCode: 'FREE',
        expiresAt: periodEnd.toISOString(),
        entitlements: compiled,
      };
    });
  }

  public async createCheckout(
    userId: string,
    customerEmail: string,
    input: CheckoutRequestInput,
    meta: RequestActorMeta,
  ) {
    const adapter = this.providers.getAdapter(input.providerCode);
    const defaultBaseOrigin = [...this.allowedOrigins][0] ?? 'http://localhost:5173';
    const successUrl = input.successRedirectUrl
      ? validateRedirectUrlAgainstAllowlist(
          input.successRedirectUrl,
          this.allowedOrigins,
          'successRedirectUrl',
        )
      : `${defaultBaseOrigin}/dashboard?checkout=submitted`;
    const cancelUrl = input.cancelRedirectUrl
      ? validateRedirectUrlAgainstAllowlist(
          input.cancelRedirectUrl,
          this.allowedOrigins,
          'cancelRedirectUrl',
        )
      : `${defaultBaseOrigin}/dashboard?checkout=cancelled`;

    return withTenantContext(this.pool, userId, async ({ client }) => {
      // Lock user row first to serialize concurrent checkout attempts with identical idempotencyKey (MED-T06-02)
      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [userId]);

      const existingOrder = await client.query<{
        id: string;
        order_number: string;
        order_type: string;
        subscription_id: string | null;
        status: string;
        currency: SupportedCurrency;
        total_amount_minor: string;
        billing_model: string;
        provider_checkout_ref: string | null;
        expires_at: Date;
        sku_code: string;
        provider_code: string;
      }>(
        `SELECT o.id, o.order_number, o.order_type, o.subscription_id, o.status,
                o.currency, o.total_amount_minor, o.billing_model,
                o.provider_checkout_ref, o.expires_at,
                pp.sku_code, pv.code AS provider_code
           FROM public.orders o
           JOIN public.plan_prices pp ON pp.id = o.plan_price_id
           JOIN public.payment_providers pv ON pv.id = o.payment_provider_id
          WHERE o.user_id = $1 AND o.idempotency_key = $2
          LIMIT 1`,
        [userId, input.idempotencyKey],
      );
      if (existingOrder.rows[0]) {
        const eo = existingOrder.rows[0];
        if (
          eo.sku_code !== input.skuCode ||
          eo.provider_code !== adapter.capabilities.providerCode
        ) {
          throw new AppError(
            409,
            'IDEMPOTENCY_KEY_PAYLOAD_MISMATCH',
            'Idempotency key was already used with a different SKU or payment provider.',
          );
        }
        return {
          idempotentReplay: true,
          orderId: eo.id,
          orderNumber: eo.order_number,
          orderType: eo.order_type,
          subscriptionId: eo.subscription_id,
          status: eo.status,
          currency: eo.currency,
          amountMinor: Number(eo.total_amount_minor),
          billingModel: eo.billing_model,
          providerCode: eo.provider_code,
          providerCheckoutRef: eo.provider_checkout_ref,
          checkoutUrl: null,
          expiresAt: eo.expires_at.toISOString(),
        };
      }

      const skuRes = await client.query<{
        price_id: string;
        sku_code: string;
        currency: SupportedCurrency;
        billing_model: 'TRIAL' | 'RECURRING' | 'FIXED_DURATION';
        interval_months: 1 | 3 | 6 | 12;
        duration_days: number;
        bonus_days: number;
        amount_minor: string;
        plan_id: string;
        plan_code: string;
        plan_name: string;
      }>(
        `SELECT pp.id AS price_id, pp.sku_code, pp.currency, pp.billing_model,
                pp.interval_months, pp.duration_days, pp.bonus_days, pp.amount_minor,
                p.id AS plan_id, p.code AS plan_code, p.name AS plan_name
           FROM public.plan_prices pp
           JOIN public.plans p ON p.id = pp.plan_id
          WHERE pp.sku_code = $1 AND pp.is_active = TRUE AND p.status = 'ACTIVE'`,
        [input.skuCode],
      );
      const sku = skuRes.rows[0];
      if (!sku) {
        throw new AppError(404, 'SKU_NOT_FOUND', `Active plan price SKU "${input.skuCode}" not found.`);
      }
      if (sku.billing_model === 'TRIAL' || sku.plan_code === 'FREE') {
        throw new AppError(
          400,
          'USE_TRIAL_ENDPOINT',
          'Use POST /api/v1/subscriptions/trial to activate the 7-day Free Trial.',
        );
      }

      const provRes = await client.query<{ id: string; is_enabled: boolean }>(
        `SELECT id, is_enabled FROM public.payment_providers WHERE code = $1`,
        [adapter.capabilities.providerCode],
      );
      const providerRow = provRes.rows[0];
      if (!providerRow || !providerRow.is_enabled) {
        throw new AppError(422, 'PAYMENT_PROVIDER_DISABLED', 'Selected payment provider is disabled.');
      }

      if (!adapter.capabilities.supportedCurrencies.includes(sku.currency)) {
        throw new AppError(
          422,
          'PROVIDER_CURRENCY_UNSUPPORTED',
          `Provider ${adapter.capabilities.providerCode} does not support currency ${sku.currency}.`,
        );
      }

      if (sku.billing_model === 'RECURRING') {
        if (!adapter.capabilities.supportsNativeRecurring) {
          throw new AppError(
            422,
            'PROVIDER_DOES_NOT_SUPPORT_RECURRING',
            `Provider ${adapter.capabilities.providerCode} supports FIXED_DURATION purchases only, not automatic recurring billing.`,
          );
        }
        if (input.recurringConsent !== true) {
          throw new AppError(
            400,
            'RECURRING_CONSENT_REQUIRED',
            'Explicit customer recurring billing consent is required for auto-renewing subscriptions.',
          );
        }
      }

      const liveSubRes = await client.query<{
        id: string;
        plan_id: string;
        billing_model: string;
      }>(
        `SELECT id, plan_id, billing_model
           FROM public.subscriptions
          WHERE user_id = $1 AND status IN ('ACTIVE', 'PAST_DUE')
          LIMIT 1`,
        [userId],
      );
      const liveSub = liveSubRes.rows[0] ?? null;

      let orderType: 'INITIAL_CHECKOUT' | 'PLAN_UPGRADE' | 'BILLING_MODEL_SWITCH' =
        'INITIAL_CHECKOUT';
      const isSameFixedTopUp =
        liveSub !== null &&
        liveSub.plan_id === sku.plan_id &&
        liveSub.billing_model === 'FIXED_DURATION' &&
        sku.billing_model === 'FIXED_DURATION';

      if (liveSub && !isSameFixedTopUp) {
        orderType =
          liveSub.plan_id !== sku.plan_id ? 'PLAN_UPGRADE' : 'BILLING_MODEL_SWITCH';
      }

      let targetSubId: string;
      const now = new Date();
      const expectedPeriodEnd = new Date(
        now.getTime() + (sku.duration_days + sku.bonus_days) * 86_400_000,
      );

      if (isSameFixedTopUp && liveSub) {
        targetSubId = liveSub.id;
      } else {
        targetSubId = uuidv7();
        const isRecurring = sku.billing_model === 'RECURRING';
        await client.query(
          `INSERT INTO public.subscriptions (
             id, user_id, plan_id, plan_price_id, billing_model, status, currency,
             payment_provider_id, auto_renew_authorized, recurring_consent_at,
             current_period_start, current_period_end
           )
           VALUES ($1, $2, $3, $4, $5, 'PENDING', $6, $7, $8, $9, $10, $11)`,
          [
            targetSubId,
            userId,
            sku.plan_id,
            sku.price_id,
            sku.billing_model,
            sku.currency,
            providerRow.id,
            isRecurring,
            isRecurring ? now : null,
            now,
            expectedPeriodEnd,
          ],
        );
      }

      const orderId = uuidv7();
      const orderNumber = generateOrderNumber();
      const amountMinor = BigInt(sku.amount_minor);

      const session = await adapter.createCheckoutSession({
        orderId,
        orderNumber,
        userId,
        customerEmail,
        currency: sku.currency,
        amountMinor,
        billingModel: sku.billing_model,
        intervalMonths: sku.interval_months,
        planCode: sku.plan_code,
        planName: sku.plan_name,
        successRedirectUrl: successUrl,
        cancelRedirectUrl: cancelUrl,
        idempotencyKey: input.idempotencyKey,
      });

      await client.query(
        `INSERT INTO public.orders (
           id, user_id, plan_id, plan_price_id, subscription_id, payment_provider_id,
           order_number, order_type, idempotency_key, billing_model, currency,
           subtotal_minor, discount_minor, tax_minor, total_amount_minor,
           provider_checkout_ref, billing_country, status, expires_at
         )
         VALUES (
           $1, $2, $3, $4, $5, $6,
           $7, $8, $9, $10, $11,
           $12, 0, 0, $12,
           $13, $14, 'PENDING', $15
         )`,
        [
          orderId,
          userId,
          sku.plan_id,
          sku.price_id,
          targetSubId,
          providerRow.id,
          orderNumber,
          orderType,
          input.idempotencyKey,
          sku.billing_model,
          sku.currency,
          amountMinor.toString(),
          session.providerCheckoutRef,
          (input.billingCountry ?? (sku.currency === 'VND' ? 'VN' : 'US')).toUpperCase(),
          session.expiresAt,
        ],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'BILLING_CHECKOUT_INITIATED',
        targetType: 'order',
        targetId: orderId,
        afterState: {
          orderNumber,
          orderType,
          skuCode: sku.sku_code,
          currency: sku.currency,
          amountMinor: Number(amountMinor),
          providerCode: adapter.capabilities.providerCode,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        idempotentReplay: false,
        orderId,
        orderNumber,
        orderType,
        subscriptionId: targetSubId,
        status: 'PENDING',
        currency: sku.currency,
        amountMinor: Number(amountMinor),
        billingModel: sku.billing_model,
        providerCode: adapter.capabilities.providerCode,
        providerCheckoutRef: session.providerCheckoutRef,
        checkoutUrl: session.checkoutUrl,
        qrImageUrl: session.qrImageUrl ?? null,
        paymentInstructions: session.paymentInstructions ?? null,
        expiresAt: session.expiresAt.toISOString(),
      };
    });
  }

  /**
   * Verifies raw webhook signature, enforces retry-safe `(provider_code, provider_event_id)` inbox
   * idempotency (`FAILED` rows are cleanly re-executed on gateway retry — HIGH-T07-01),
   * validates exact amount/currency/ownership, and settles ACID transactions.
   */
  public async processProviderWebhook(params: {
    providerParam: string;
    rawBody: Buffer;
    headers: Record<string, string | string[] | undefined>;
    requestId: string;
  }): Promise<{
    processed: boolean;
    duplicate?: boolean;
    quarantined?: boolean;
    ignoredStale?: boolean;
    eventType: string;
  }> {
    const adapter = this.providers.getAdapter(params.providerParam);
    const verified = await adapter.verifyWebhook(params.rawBody, params.headers);

    if (!verified.providerEventId) {
      throw new AppError(400, 'WEBHOOK_MISSING_EVENT_ID', 'Webhook payload lacks unique event ID.');
    }

    // Step 1: Retry-safe Webhook Inbox Registration (HIGH-T07-01 remediated)
    const inbox = await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      const provRes = await client.query<{ id: string }>(
        `SELECT id FROM public.payment_providers WHERE code = $1`,
        [verified.providerCode],
      );
      const providerId = provRes.rows[0]?.id;
      if (!providerId) {
        throw new AppError(400, 'PROVIDER_NOT_SEEDED', `Provider ${verified.providerCode} not found.`);
      }

      const whId = uuidv7();
      const ins = await client.query<{ id: string }>(
        `INSERT INTO public.payment_webhook_events (
           id, payment_provider_id, provider_code, provider_event_id,
           event_type, signature_verified, processing_status, payload_redacted, payload_sha256
         )
         VALUES ($1, $2, $3, $4, $5, TRUE, 'PROCESSING', $6::jsonb, $7)
         ON CONFLICT (provider_code, provider_event_id) DO NOTHING
         RETURNING id`,
        [
          whId,
          providerId,
          verified.providerCode,
          verified.providerEventId,
          verified.eventType,
          JSON.stringify(verified.redactedPayload),
          verified.rawPayloadSha256,
        ],
      );

      if (ins.rowCount && ins.rows[0]) {
        return { duplicate: false as const, webhookRowId: ins.rows[0].id, providerId };
      }

      // Row already exists -> lock FOR UPDATE and check whether it completed or failed previously!
      const existing = await client.query<{ id: string; processing_status: string }>(
        `SELECT id, processing_status
           FROM public.payment_webhook_events
          WHERE provider_code = $1 AND provider_event_id = $2
          FOR UPDATE`,
        [verified.providerCode, verified.providerEventId],
      );
      const row = existing.rows[0]!;
      if (
        row.processing_status === 'SUCCEEDED' ||
        row.processing_status === 'IGNORED_DUPLICATE' ||
        row.processing_status === 'IGNORED_STALE' ||
        row.processing_status === 'QUARANTINED_MISMATCH'
      ) {
        return { duplicate: true as const, webhookRowId: null, providerId };
      }

      // Transient FAILED (or interrupted PROCESSING) -> reset to PROCESSING and retry settlement!
      await client.query(
        `UPDATE public.payment_webhook_events
            SET processing_status = 'PROCESSING',
                error_message = NULL,
                processed_at = NULL
          WHERE id = $1`,
        [row.id],
      );
      return { duplicate: false as const, webhookRowId: row.id, providerId };
    });

    if (inbox.duplicate) {
      return { processed: false, duplicate: true, eventType: verified.eventType };
    }

    const webhookRowId = inbox.webhookRowId!;
    const providerId = inbox.providerId;

    try {
      if (verified.eventType === 'PAYMENT_SUCCEEDED') {
        return await this.handleCheckoutPaymentSucceeded(
          verified,
          providerId,
          webhookRowId,
          params.requestId,
        );
      }

      if (verified.eventType === 'SUBSCRIPTION_RENEWED') {
        return await this.handleOffSessionRecurringRenewal(
          verified,
          providerId,
          webhookRowId,
          params.requestId,
        );
      }

      if (
        verified.eventType === 'PAYMENT_FAILED' ||
        verified.eventType === 'SUBSCRIPTION_RENEWAL_FAILED'
      ) {
        return await this.handlePaymentOrRenewalFailure(
          verified,
          providerId,
          webhookRowId,
          params.requestId,
        );
      }

      if (verified.eventType === 'SUBSCRIPTION_CANCELLED') {
        return await this.handleProviderSubscriptionCancelled(
          verified,
          providerId,
          webhookRowId,
          params.requestId,
        );
      }

      if (verified.eventType === 'PAYMENT_REFUNDED') {
        return await this.handleWebhookRefunded(verified, webhookRowId, params.requestId);
      }

      throw new AppError(400, 'UNHANDLED_WEBHOOK_EVENT', `Unhandled event: ${verified.eventType}`);
    } catch (err) {
      await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'FAILED',
                  error_message = $2,
                  processed_at = NOW()
            WHERE id = $1 AND processing_status = 'PROCESSING'`,
          [webhookRowId, (err instanceof Error ? err.message : String(err)).slice(0, 250)],
        );
      });
      throw err;
    }
  }

  private async handleCheckoutPaymentSucceeded(
    event: VerifiedWebhookEvent,
    providerId: string,
    webhookRowId: string,
    requestId: string,
  ) {
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{
        order_id: string;
        user_id: string;
        subscription_id: string | null;
      }>(`SELECT * FROM public.fn_resolve_order_tenant($1, $2, $3)`, [
        event.orderId ?? null,
        event.orderNumber ?? null,
        event.providerCheckoutRef ?? null,
      ]);
      return res.rows[0] ?? null;
    });

    if (!resolved) {
      throw new AppError(404, 'WEBHOOK_ORDER_NOT_FOUND', 'Referenced checkout order does not exist.');
    }

    const txOutcome = await withTenantContext(
      this.pool,
      resolved.user_id,
      async ({ client }) => {
        const orderRes = await client.query<{
          id: string;
          user_id: string;
          plan_id: string;
          plan_price_id: string;
          subscription_id: string | null;
          order_number: string;
          order_type: string;
          billing_model: string;
          currency: SupportedCurrency;
          subtotal_minor: string;
          discount_minor: string;
          tax_minor: string;
          total_amount_minor: string;
          billing_country: string;
          status: string;
        }>(
          `SELECT id, user_id, plan_id, plan_price_id, subscription_id,
                  order_number, order_type, billing_model, currency,
                  subtotal_minor, discount_minor, tax_minor, total_amount_minor,
                  billing_country, status
             FROM public.orders
            WHERE id = $1
            FOR UPDATE`,
          [resolved.order_id],
        );
        const order = orderRes.rows[0]!;

        if (order.status === 'PAID' || order.status === 'REFUNDED') {
          return { kind: 'ALREADY_SETTLED' as const, orderId: order.id };
        }

        const expectedAmount = BigInt(order.total_amount_minor);
        if (event.currency !== order.currency || event.amountMinor !== expectedAmount) {
          await appendAuditLog(client, {
            actorUserId: null,
            actorRole: 'SYSTEM',
            tenantUserId: order.user_id,
            action: 'PAYMENT_WEBHOOK_QUARANTINED_MISMATCH',
            targetType: 'order',
            targetId: order.id,
            afterState: {
              expectedCurrency: order.currency,
              actualCurrency: event.currency,
              expectedAmountMinor: Number(expectedAmount),
              actualAmountMinor: Number(event.amountMinor),
              providerEventId: event.providerEventId,
            },
            requestId,
          });
          return { kind: 'MISMATCH' as const, orderId: order.id };
        }

        const priceRes = await client.query<{
          duration_days: number;
          bonus_days: number;
          plan_code: string;
          plan_name: string;
          tier_value_weight: number;
        }>(
          `SELECT pp.duration_days, pp.bonus_days,
                  p.code AS plan_code, p.name AS plan_name, p.tier_value_weight
             FROM public.plan_prices pp
             JOIN public.plans p ON p.id = pp.plan_id
            WHERE pp.id = $1`,
          [order.plan_price_id],
        );
        const price = priceRes.rows[0]!;
        const purchasedSec = BigInt(price.duration_days + price.bonus_days) * 86_400n;

        const liveSubRes = await client.query<{
          id: string;
          plan_id: string;
          billing_model: string;
          status: string;
          current_period_end: Date;
          provider_subscription_ref: string | null;
          payment_provider_code: string | null;
          old_tier_weight: number;
        }>(
          `SELECT s.id, s.plan_id, s.billing_model, s.status, s.current_period_end,
                  s.provider_subscription_ref, pv.code AS payment_provider_code,
                  p.tier_value_weight AS old_tier_weight
             FROM public.subscriptions s
             JOIN public.plans p ON p.id = s.plan_id
             LEFT JOIN public.payment_providers pv ON pv.id = s.payment_provider_id
            WHERE s.user_id = $1 AND s.status IN ('ACTIVE', 'PAST_DUE')
            FOR UPDATE OF s`,
          [order.user_id],
        );
        const liveSub = liveSubRes.rows[0] ?? null;

        let effectiveSubId = order.subscription_id ?? uuidv7();
        let oldProviderToCancel: { code: string; ref: string } | null = null;
        const now = new Date();
        let finalPeriodEnd: Date;
        let eventFromStatus = 'PENDING';
        let eventPeriodEndBefore: Date | null = null;
        let eventTypeLabel = 'PAYMENT_ACTIVATED';

        if (
          liveSub &&
          (liveSub.id === order.subscription_id ||
            (liveSub.plan_id === order.plan_id &&
              liveSub.billing_model === 'FIXED_DURATION' &&
              order.billing_model === 'FIXED_DURATION'))
        ) {
          effectiveSubId = liveSub.id;
          eventFromStatus = liveSub.status;
          eventPeriodEndBefore = liveSub.current_period_end;
          eventTypeLabel = 'FIXED_DURATION_TOPUP';
          const anchorMs = Math.max(now.getTime(), liveSub.current_period_end.getTime());
          finalPeriodEnd = new Date(anchorMs + Number(purchasedSec) * 1000);

          await client.query(
            `UPDATE public.subscriptions
                SET status = 'ACTIVE',
                    grace_period_ends_at = NULL,
                    current_period_end = $2
              WHERE id = $1`,
            [effectiveSubId, finalPeriodEnd],
          );

          if (order.subscription_id && order.subscription_id !== liveSub.id) {
            await client.query(
              `UPDATE public.subscriptions SET status = 'CANCELLED', cancelled_at = NOW() WHERE id = $1`,
              [order.subscription_id],
            );
          }
        } else {
          let carryoverNewSec = 0n;
          if (
            liveSub &&
            liveSub.status === 'ACTIVE' &&
            liveSub.billing_model !== 'TRIAL' &&
            liveSub.current_period_end.getTime() > now.getTime()
          ) {
            const remainingOldSec = BigInt(
              Math.floor((liveSub.current_period_end.getTime() - now.getTime()) / 1000),
            );
            carryoverNewSec =
              (remainingOldSec * BigInt(liveSub.old_tier_weight)) /
              BigInt(price.tier_value_weight);
          }

          if (liveSub) {
            await client.query(
              `UPDATE public.subscriptions
                  SET status = 'SUPERSEDED',
                      auto_renew_authorized = FALSE,
                      superseded_by_subscription_id = $2
                WHERE id = $1`,
              [liveSub.id, effectiveSubId],
            );

            await client.query(
              `INSERT INTO public.subscription_events (
                 id, subscription_id, user_id, event_type, from_status, to_status,
                 period_end_before, period_end_after, metadata
               )
               VALUES ($1, $2, $3, 'SUBSCRIPTION_SUPERSEDED', $4, 'SUPERSEDED', $5, $5, $6::jsonb)`,
              [
                uuidv7(),
                liveSub.id,
                order.user_id,
                liveSub.status,
                liveSub.current_period_end,
                JSON.stringify({
                  supersededBySubscriptionId: effectiveSubId,
                  carryoverNewSec: Number(carryoverNewSec),
                }),
              ],
            );

            if (liveSub.provider_subscription_ref && liveSub.payment_provider_code) {
              oldProviderToCancel = {
                code: liveSub.payment_provider_code,
                ref: liveSub.provider_subscription_ref,
              };
            }
          }

          finalPeriodEnd = new Date(
            now.getTime() + Number(purchasedSec + carryoverNewSec) * 1000,
          );

          await client.query(
            `UPDATE public.subscriptions
                SET status = 'ACTIVE',
                    provider_subscription_ref = COALESCE($2, provider_subscription_ref),
                    current_period_start = $3,
                    current_period_end = $4,
                    grace_period_ends_at = NULL
              WHERE id = $1`,
            [effectiveSubId, event.providerSubscriptionRef ?? null, now, finalPeriodEnd],
          );
        }

        const txId = uuidv7();
        const txIns = await client.query<{ id: string }>(
          `INSERT INTO public.payment_transactions (
             id, order_id, user_id, subscription_id, payment_provider_id,
             provider_code, provider_transaction_id, idempotency_key,
             currency, amount_minor, status, last_provider_event_at, paid_at
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'SUCCEEDED', $11, NOW())
           ON CONFLICT (provider_code, provider_transaction_id) DO UPDATE
             SET status = 'SUCCEEDED',
                 paid_at = COALESCE(public.payment_transactions.paid_at, NOW())
           RETURNING id`,
          [
            txId,
            order.id,
            order.user_id,
            effectiveSubId,
            providerId,
            event.providerCode,
            event.providerTransactionId,
            `tx:${event.providerCode}:${event.providerTransactionId}`,
            order.currency,
            order.total_amount_minor,
            event.occurredAt,
          ],
        );
        const persistedTxId = txIns.rows[0]!.id;

        await client.query(
          `UPDATE public.orders
              SET status = 'PAID',
                  subscription_id = $2
            WHERE id = $1`,
          [order.id, effectiveSubId],
        );

        await client.query(
          `INSERT INTO public.subscription_events (
             id, subscription_id, user_id, triggered_by_transaction_id,
             event_type, from_status, to_status, period_end_before, period_end_after, metadata
           )
           VALUES ($1, $2, $3, $4, $5, $6, 'ACTIVE', $7, $8, $9::jsonb)`,
          [
            uuidv7(),
            effectiveSubId,
            order.user_id,
            persistedTxId,
            eventTypeLabel,
            eventFromStatus,
            eventPeriodEndBefore,
            finalPeriodEnd,
            JSON.stringify({ orderNumber: order.order_number, orderType: order.order_type }),
          ],
        );

        const custRes = await client.query<{ email: string; full_name: string }>(
          `SELECT u.email, p.full_name
             FROM public.users u
             JOIN public.user_profiles p ON p.user_id = u.id
            WHERE u.id = $1`,
          [order.user_id],
        );
        const cust = custRes.rows[0]!;

        await client.query(
          `INSERT INTO public.invoices (
             id, user_id, order_id, payment_transaction_id, subscription_id,
             invoice_number, currency, subtotal_minor, discount_minor, tax_minor, total_minor,
             customer_name_snapshot, customer_email_snapshot, customer_country_snapshot,
             line_items, status
           )
           VALUES (
             $1, $2, $3, $4, $5,
             $6, $7, $8, $9, $10, $11,
             $12, $13, $14,
             $15::jsonb, 'ISSUED'
           )
           ON CONFLICT (payment_transaction_id) DO NOTHING`,
          [
            uuidv7(),
            order.user_id,
            order.id,
            persistedTxId,
            effectiveSubId,
            generateInvoiceNumber(),
            order.currency,
            order.subtotal_minor,
            order.discount_minor,
            order.tax_minor,
            order.total_amount_minor,
            cust.full_name,
            cust.email,
            order.billing_country,
            JSON.stringify([
              {
                planCode: price.plan_code,
                description: price.plan_name,
                durationDays: price.duration_days + price.bonus_days,
                amountMinor: Number(order.total_amount_minor),
              },
            ]),
          ],
        );

        const licEventLabel =
          order.order_type === 'PLAN_UPGRADE'
            ? 'PLAN_UPGRADED'
            : order.order_type === 'BILLING_MODEL_SWITCH'
              ? 'BILLING_MODEL_SWITCHED'
              : 'SUBSCRIPTION_ACTIVATED';

        await recompileEntitlementsAndLicenseInsideTx(client, order.user_id, licEventLabel);

        await enqueueNotification(client, {
          userId: order.user_id,
          channel: 'EMAIL',
          templateCode: 'PAYMENT_RECEIPT_ISSUED',
          idempotencyKey: `receipt:${persistedTxId}`,
          recipient: cust.email,
          safePayload: {
            orderNumber: order.order_number,
            currency: order.currency,
            amountMinor: Number(order.total_amount_minor),
          },
        });

        await appendAuditLog(client, {
          actorUserId: null,
          actorRole: 'SYSTEM',
          tenantUserId: order.user_id,
          action: 'BILLING_PAYMENT_SUCCEEDED',
          targetType: 'subscription',
          targetId: effectiveSubId,
          afterState: {
            orderId: order.id,
            paymentTransactionId: persistedTxId,
            planCode: price.plan_code,
            periodEnd: finalPeriodEnd.toISOString(),
          },
          requestId,
        });

        return {
          kind: 'SETTLED' as const,
          orderId: order.id,
          paymentTransactionId: persistedTxId,
          paidDurationDays: price.duration_days,
          planCode: price.plan_code,
          tierValueWeight: price.tier_value_weight,
          oldProviderToCancel,
        };
      },
    );

    if (txOutcome.kind === 'MISMATCH') {
      await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'QUARANTINED_MISMATCH',
                  order_id = $2,
                  error_message = 'Amount or currency mismatch against checkout order',
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId, txOutcome.orderId],
        );
      });
      return { processed: false, quarantined: true, eventType: event.eventType };
    }

    if (txOutcome.kind === 'ALREADY_SETTLED') {
      await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'IGNORED_DUPLICATE',
                  order_id = $2,
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId, txOutcome.orderId],
        );
      });
      return { processed: false, duplicate: true, eventType: event.eventType };
    }

    if (txOutcome.oldProviderToCancel) {
      try {
        const oldAdapter = this.providers.getAdapter(txOutcome.oldProviderToCancel.code);
        await oldAdapter.cancelRecurringPayment(txOutcome.oldProviderToCancel.ref);
      } catch {
        // Local status is already SUPERSEDED
      }
    }

    await this.affiliate.creditReferrerOnVerifiedPayment({
      buyerUserId: resolved.user_id,
      orderId: txOutcome.orderId,
      paymentTransactionId: txOutcome.paymentTransactionId,
      paidDurationDays: txOutcome.paidDurationDays,
      buyerPlanCode: txOutcome.planCode,
      buyerPlanTierValueWeight: txOutcome.tierValueWeight,
      requestId,
    });

    await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `UPDATE public.payment_webhook_events
            SET processing_status = 'SUCCEEDED',
                order_id = $2,
                payment_transaction_id = $3,
                processed_at = NOW()
          WHERE id = $1`,
        [webhookRowId, txOutcome.orderId, txOutcome.paymentTransactionId],
      );
    });

    return { processed: true, eventType: event.eventType };
  }

  private async handleOffSessionRecurringRenewal(
    event: VerifiedWebhookEvent,
    providerId: string,
    webhookRowId: string,
    requestId: string,
  ) {
    if (!event.providerSubscriptionRef) {
      throw new AppError(
        400,
        'WEBHOOK_MISSING_SUBSCRIPTION_REF',
        'SUBSCRIPTION_RENEWED requires providerSubscriptionRef.',
      );
    }

    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ subscription_id: string; user_id: string }>(
        `SELECT * FROM public.fn_resolve_subscription_tenant_by_provider_ref($1, $2)`,
        [providerId, event.providerSubscriptionRef],
      );
      return res.rows[0] ?? null;
    });

    if (!resolved) {
      throw new AppError(404, 'WEBHOOK_SUBSCRIPTION_NOT_FOUND', 'Subscription mandate not found.');
    }

    const outcome = await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      const subRes = await client.query<{
        id: string;
        user_id: string;
        plan_id: string;
        plan_price_id: string;
        billing_model: string;
        status: string;
        auto_renew_authorized: boolean;
        currency: SupportedCurrency;
        current_period_end: Date;
        amount_minor: string;
        duration_days: number;
        plan_code: string;
        plan_name: string;
        tier_value_weight: number;
      }>(
        `SELECT s.id, s.user_id, s.plan_id, s.plan_price_id, s.billing_model,
                s.status, s.auto_renew_authorized, s.currency, s.current_period_end,
                pp.amount_minor, pp.duration_days,
                p.code AS plan_code, p.name AS plan_name, p.tier_value_weight
           FROM public.subscriptions s
           JOIN public.plan_prices pp ON pp.id = s.plan_price_id
           JOIN public.plans p ON p.id = s.plan_id
          WHERE s.id = $1
          FOR UPDATE OF s`,
        [resolved.subscription_id],
      );
      const sub = subRes.rows[0]!;

      // Deduplicate Cycle-1 `invoice.paid` sharing the same payment_intent as `checkout.session.completed` (HIGH-T07-01)
      const existingTx = await client.query<{ id: string }>(
        `SELECT id FROM public.payment_transactions
          WHERE provider_code = $1 AND provider_transaction_id = $2
          LIMIT 1`,
        [event.providerCode, event.providerTransactionId],
      );
      if ((existingTx.rowCount ?? 0) > 0) {
        return { kind: 'DUPLICATE_TX' as const };
      }

      // Never allow SUBSCRIPTION_RENEWED to reactivate PENDING, SUSPENDED, CANCELLED, SUPERSEDED, or REFUNDED rows (HIGH-T07-01)
      if (
        sub.billing_model !== 'RECURRING' ||
        !sub.auto_renew_authorized ||
        (sub.status !== 'ACTIVE' && sub.status !== 'PAST_DUE')
      ) {
        return { kind: 'STALE' as const };
      }

      if (event.currency !== sub.currency || event.amountMinor !== BigInt(sub.amount_minor)) {
        return { kind: 'MISMATCH' as const };
      }

      const renewalIdemKey = `renewal:${event.providerCode}:${event.providerTransactionId}`;
      const orderId = uuidv7();
      const orderNumber = generateOrderNumber();

      const orderIns = await client.query<{ id: string }>(
        `INSERT INTO public.orders (
           id, user_id, plan_id, plan_price_id, subscription_id, payment_provider_id,
           order_number, order_type, idempotency_key, billing_model, currency,
           subtotal_minor, discount_minor, tax_minor, total_amount_minor,
           status, expires_at
         )
         VALUES (
           $1, $2, $3, $4, $5, $6,
           $7, 'RECURRING_RENEWAL', $8, 'RECURRING', $9,
           $10, 0, 0, $10,
           'PAID', NOW() + INTERVAL '1 hour'
         )
         ON CONFLICT (user_id, idempotency_key) DO NOTHING
         RETURNING id`,
        [
          orderId,
          sub.user_id,
          sub.plan_id,
          sub.plan_price_id,
          sub.id,
          providerId,
          orderNumber,
          renewalIdemKey,
          sub.currency,
          sub.amount_minor,
        ],
      );

      if (orderIns.rowCount === 0) {
        return { kind: 'DUPLICATE_TX' as const };
      }

      const txId = uuidv7();
      await client.query(
        `INSERT INTO public.payment_transactions (
           id, order_id, user_id, subscription_id, payment_provider_id,
           provider_code, provider_transaction_id, idempotency_key,
           currency, amount_minor, status, last_provider_event_at, paid_at
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'SUCCEEDED', $11, NOW())`,
        [
          txId,
          orderId,
          sub.user_id,
          sub.id,
          providerId,
          event.providerCode,
          event.providerTransactionId,
          renewalIdemKey,
          sub.currency,
          sub.amount_minor,
          event.occurredAt,
        ],
      );

      const anchorMs = Math.max(Date.now(), sub.current_period_end.getTime());
      const nextPeriodEnd = new Date(anchorMs + sub.duration_days * 86_400_000);

      await client.query(
        `UPDATE public.subscriptions
            SET status = 'ACTIVE',
                grace_period_ends_at = NULL,
                current_period_end = $2
          WHERE id = $1`,
        [sub.id, nextPeriodEnd],
      );

      await client.query(
        `INSERT INTO public.subscription_events (
           id, subscription_id, user_id, triggered_by_transaction_id,
           event_type, from_status, to_status, period_end_before, period_end_after
         )
         VALUES ($1, $2, $3, $4, 'RECURRING_RENEWED', $5, 'ACTIVE', $6, $7)`,
        [
          uuidv7(),
          sub.id,
          sub.user_id,
          txId,
          sub.status,
          sub.current_period_end,
          nextPeriodEnd,
        ],
      );

      const custRes = await client.query<{
        email: string;
        full_name: string;
        country_code: string;
      }>(
        `SELECT u.email, p.full_name, p.country_code
           FROM public.users u
           JOIN public.user_profiles p ON p.user_id = u.id
          WHERE u.id = $1`,
        [sub.user_id],
      );
      const cust = custRes.rows[0]!;

      await client.query(
        `INSERT INTO public.invoices (
           id, user_id, order_id, payment_transaction_id, subscription_id,
           invoice_number, currency, subtotal_minor, discount_minor, tax_minor, total_minor,
           customer_name_snapshot, customer_email_snapshot, customer_country_snapshot,
           line_items, status
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0, 0, $8, $9, $10, $11, $12::jsonb, 'ISSUED')`,
        [
          uuidv7(),
          sub.user_id,
          orderId,
          txId,
          sub.id,
          generateInvoiceNumber(),
          sub.currency,
          sub.amount_minor,
          cust.full_name,
          cust.email,
          cust.country_code,
          JSON.stringify([
            {
              planCode: sub.plan_code,
              description: `${sub.plan_name} (Recurring Renewal)`,
              durationDays: sub.duration_days,
              amountMinor: Number(sub.amount_minor),
            },
          ]),
        ],
      );

      await recompileEntitlementsAndLicenseInsideTx(client, sub.user_id, 'LICENSE_RENEWED');

      await appendAuditLog(client, {
        actorUserId: null,
        actorRole: 'SYSTEM',
        tenantUserId: sub.user_id,
        action: 'BILLING_RECURRING_RENEWED',
        targetType: 'subscription',
        targetId: sub.id,
        afterState: { orderId, paymentTransactionId: txId, nextPeriodEnd: nextPeriodEnd.toISOString() },
        requestId,
      });

      return {
        kind: 'RENEWED' as const,
        orderId,
        txId,
        durationDays: sub.duration_days,
        planCode: sub.plan_code,
        tierValueWeight: sub.tier_value_weight,
      };
    });

    if (outcome.kind === 'MISMATCH') {
      await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'QUARANTINED_MISMATCH',
                  error_message = 'Recurring renewal amount/currency mismatch',
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId],
        );
      });
      return { processed: false, quarantined: true, eventType: event.eventType };
    }

    if (outcome.kind === 'DUPLICATE_TX') {
      await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'IGNORED_DUPLICATE',
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId],
        );
      });
      return { processed: false, duplicate: true, eventType: event.eventType };
    }

    if (outcome.kind === 'STALE') {
      await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'IGNORED_STALE',
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId],
        );
      });
      return { processed: false, ignoredStale: true, eventType: event.eventType };
    }

    await this.affiliate.creditReferrerOnVerifiedPayment({
      buyerUserId: resolved.user_id,
      orderId: outcome.orderId,
      paymentTransactionId: outcome.txId,
      paidDurationDays: outcome.durationDays,
      buyerPlanCode: outcome.planCode,
      buyerPlanTierValueWeight: outcome.tierValueWeight,
      requestId,
    });

    await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `UPDATE public.payment_webhook_events
            SET processing_status = 'SUCCEEDED',
                order_id = $2,
                payment_transaction_id = $3,
                processed_at = NOW()
          WHERE id = $1`,
        [webhookRowId, outcome.orderId, outcome.txId],
      );
    });

    return { processed: true, eventType: event.eventType };
  }

  private async handlePaymentOrRenewalFailure(
    event: VerifiedWebhookEvent,
    providerId: string,
    webhookRowId: string,
    requestId: string,
  ) {
    if (event.eventType === 'SUBSCRIPTION_RENEWAL_FAILED' && event.providerSubscriptionRef) {
      const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
        const res = await client.query<{ subscription_id: string; user_id: string }>(
          `SELECT * FROM public.fn_resolve_subscription_tenant_by_provider_ref($1, $2)`,
          [providerId, event.providerSubscriptionRef],
        );
        return res.rows[0] ?? null;
      });

      if (resolved) {
        await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
          const subRes = await client.query<{
            id: string;
            status: string;
            current_period_end: Date;
            grace_period_days: number;
          }>(
            `SELECT s.id, s.status, s.current_period_end, p.grace_period_days
               FROM public.subscriptions s
               JOIN public.plans p ON p.id = s.plan_id
              WHERE s.id = $1
              FOR UPDATE OF s`,
            [resolved.subscription_id],
          );
          const sub = subRes.rows[0];
          if (sub && sub.status === 'ACTIVE') {
            const graceEnds = new Date(
              Math.max(Date.now(), sub.current_period_end.getTime()) +
                Math.max(1, sub.grace_period_days) * 86_400_000,
            );
            await client.query(
              `UPDATE public.subscriptions
                  SET status = 'PAST_DUE',
                      grace_period_ends_at = $2
                WHERE id = $1`,
              [sub.id, graceEnds],
            );

            await client.query(
              `INSERT INTO public.subscription_events (
                 id, subscription_id, user_id, event_type, from_status, to_status,
                 period_end_before, period_end_after, metadata
               )
               VALUES ($1, $2, $3, 'RENEWAL_FAILED_ENTERED_GRACE', 'ACTIVE', 'PAST_DUE', $4, $4, $5::jsonb)`,
              [
                uuidv7(),
                sub.id,
                resolved.user_id,
                sub.current_period_end,
                JSON.stringify({ gracePeriodEndsAt: graceEnds.toISOString() }),
              ],
            );

            await recompileEntitlementsAndLicenseInsideTx(
              client,
              resolved.user_id,
              'ENTERED_PAST_DUE_GRACE',
            );

            await appendAuditLog(client, {
              actorUserId: null,
              actorRole: 'SYSTEM',
              tenantUserId: resolved.user_id,
              action: 'BILLING_RENEWAL_FAILED_PAST_DUE',
              targetType: 'subscription',
              targetId: sub.id,
              afterState: { gracePeriodEndsAt: graceEnds.toISOString() },
              requestId,
            });
          }
        });
      }
    } else if (event.orderId || event.orderNumber || event.providerCheckoutRef) {
      const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
        const res = await client.query<{ order_id: string; user_id: string }>(
          `SELECT order_id, user_id FROM public.fn_resolve_order_tenant($1, $2, $3)`,
          [event.orderId ?? null, event.orderNumber ?? null, event.providerCheckoutRef ?? null],
        );
        return res.rows[0] ?? null;
      });

      if (resolved) {
        const stale = await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
          const ordRes = await client.query<{ status: string; subscription_id: string | null }>(
            `SELECT status, subscription_id FROM public.orders WHERE id = $1 FOR UPDATE`,
            [resolved.order_id],
          );
          const ord = ordRes.rows[0];
          if (!ord || ord.status === 'PAID' || ord.status === 'REFUNDED') {
            return true;
          }
          await client.query(`UPDATE public.orders SET status = 'FAILED' WHERE id = $1`, [
            resolved.order_id,
          ]);
          return false;
        });

        if (stale) {
          await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
            await client.query(
              `UPDATE public.payment_webhook_events
                  SET processing_status = 'IGNORED_STALE',
                      order_id = $2,
                      processed_at = NOW()
                WHERE id = $1`,
              [webhookRowId, resolved.order_id],
            );
          });
          return { processed: false, ignoredStale: true, eventType: event.eventType };
        }
      }
    }

    await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `UPDATE public.payment_webhook_events
            SET processing_status = 'SUCCEEDED',
                processed_at = NOW()
          WHERE id = $1`,
        [webhookRowId],
      );
    });

    return { processed: true, eventType: event.eventType };
  }

  private async handleProviderSubscriptionCancelled(
    event: VerifiedWebhookEvent,
    providerId: string,
    webhookRowId: string,
    requestId: string,
  ) {
    if (event.providerSubscriptionRef) {
      const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
        const res = await client.query<{ subscription_id: string; user_id: string }>(
          `SELECT * FROM public.fn_resolve_subscription_tenant_by_provider_ref($1, $2)`,
          [providerId, event.providerSubscriptionRef],
        );
        return res.rows[0] ?? null;
      });

      if (resolved) {
        await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
          await client.query(
            `UPDATE public.subscriptions
                SET auto_renew_authorized = FALSE,
                    cancel_at_period_end = TRUE,
                    cancelled_at = COALESCE(cancelled_at, NOW())
              WHERE id = $1 AND status IN ('ACTIVE', 'PAST_DUE')`,
            [resolved.subscription_id],
          );
          await appendAuditLog(client, {
            actorUserId: null,
            actorRole: 'SYSTEM',
            tenantUserId: resolved.user_id,
            action: 'BILLING_PROVIDER_SUBSCRIPTION_CANCELLED',
            targetType: 'subscription',
            targetId: resolved.subscription_id,
            requestId,
          });
        });
      }
    }

    await withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      await client.query(
        `UPDATE public.payment_webhook_events
            SET processing_status = 'SUCCEEDED', processed_at = NOW()
          WHERE id = $1`,
        [webhookRowId],
      );
    });

    return { processed: true, eventType: event.eventType };
  }

  private async handleWebhookRefunded(
    event: VerifiedWebhookEvent,
    webhookRowId: string,
    requestId: string,
  ) {
    return withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      const txRes = await client.query<{
        id: string;
        user_id: string;
        order_id: string;
        subscription_id: string | null;
        currency: SupportedCurrency;
        amount_minor: string;
        status: string;
      }>(
        `SELECT id, user_id, order_id, subscription_id, currency, amount_minor, status
           FROM public.payment_transactions
          WHERE provider_code = $1 AND provider_transaction_id = $2
          FOR UPDATE`,
        [event.providerCode, event.providerTransactionId],
      );
      const tx = txRes.rows[0];
      if (!tx) {
        throw new AppError(404, 'REFUND_TRANSACTION_NOT_FOUND', 'Original payment transaction not found.');
      }

      const originalAmount = BigInt(tx.amount_minor);
      if (
        (tx.status !== 'SUCCEEDED' && tx.status !== 'REFUNDED') ||
        event.currency !== tx.currency ||
        event.amountMinor <= 0n ||
        event.amountMinor > originalAmount
      ) {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'QUARANTINED_MISMATCH',
                  payment_transaction_id = $2,
                  order_id = $3,
                  error_message = 'Refund webhook failed currency, amount, or transaction state validation',
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId, tx.id, tx.order_id],
        );
        return { processed: false, quarantined: true, eventType: event.eventType };
      }

      // Deduplicate if this provider_refund_id was already recorded (e.g. initiated via Admin Refund API — HIGH-T06-01)
      if (event.providerRefundId) {
        const dupRef = await client.query(
          `SELECT 1 FROM public.payment_refunds
            WHERE provider_code = $1 AND provider_refund_id = $2
            LIMIT 1`,
          [event.providerCode, event.providerRefundId],
        );
        if ((dupRef.rowCount ?? 0) > 0) {
          await client.query(
            `UPDATE public.payment_webhook_events
                SET processing_status = 'IGNORED_DUPLICATE',
                    payment_transaction_id = $2,
                    order_id = $3,
                    processed_at = NOW()
              WHERE id = $1`,
            [webhookRowId, tx.id, tx.order_id],
          );
          return { processed: false, duplicate: true, eventType: event.eventType };
        }
      }

      const sumRes = await client.query<{ total: string }>(
        `SELECT COALESCE(SUM(amount_minor), 0)::TEXT AS total
           FROM public.payment_refunds
          WHERE payment_transaction_id = $1 AND status IN ('SUCCEEDED', 'PENDING_MANUAL_SETTLEMENT', 'PROCESSING')`,
        [tx.id],
      );
      const alreadyRefunded = BigInt(sumRes.rows[0]?.total ?? '0');
      const remainingRefundable = originalAmount - alreadyRefunded;

      if (remainingRefundable <= 0n) {
        await client.query(
          `UPDATE public.payment_webhook_events
              SET processing_status = 'IGNORED_DUPLICATE',
                  payment_transaction_id = $2,
                  order_id = $3,
                  processed_at = NOW()
            WHERE id = $1`,
          [webhookRowId, tx.id, tx.order_id],
        );
        return { processed: false, duplicate: true, eventType: event.eventType };
      }

      const effectiveRefundMinor =
        event.amountMinor < remainingRefundable ? event.amountMinor : remainingRefundable;

      await this.applyVerifiedRefundInsidePrivilegedTx(client, {
        tx,
        refundAmountMinor: effectiveRefundMinor,
        providerCode: event.providerCode,
        providerRefundId: event.providerRefundId ?? `wh_ref_${event.providerEventId}`,
        idempotencyKey: `wh-refund:${event.providerCode}:${event.providerEventId}`,
        reason: 'Provider webhook refund notification',
        refundStatus: 'SUCCEEDED',
        approvedByUserId: null,
        requestId,
      });

      await client.query(
        `UPDATE public.payment_webhook_events
            SET processing_status = 'SUCCEEDED',
                payment_transaction_id = $2,
                order_id = $3,
                processed_at = NOW()
          WHERE id = $1`,
        [webhookRowId, tx.id, tx.order_id],
      );

      return { processed: true, eventType: event.eventType };
    });
  }

  public async adminRefundTransaction(params: {
    adminUserId: string;
    adminRole: PrivilegedActorRole;
    paymentTransactionId: string;
    amountMinor?: number;
    reason: string;
    idempotencyKey: string;
    justification: string;
    ipAddress: string;
    userAgent: string;
    requestId: string;
  }) {
    return withPrivilegedContext(
      this.pool,
      params.adminRole,
      params.adminUserId,
      async ({ client }) => {
        const txRes = await client.query<{
          id: string;
          user_id: string;
          order_id: string;
          subscription_id: string | null;
          provider_code: PaymentProviderCode;
          provider_transaction_id: string;
          currency: SupportedCurrency;
          amount_minor: string;
          status: string;
        }>(
          `SELECT id, user_id, order_id, subscription_id, provider_code,
                  provider_transaction_id, currency, amount_minor, status
             FROM public.payment_transactions
            WHERE id = $1
            FOR UPDATE`,
          [params.paymentTransactionId],
        );
        const tx = txRes.rows[0];
        if (!tx) {
          throw new AppError(404, 'PAYMENT_TRANSACTION_NOT_FOUND', 'Payment transaction not found.');
        }

        // Check idempotency key FIRST before balance check or gateway call (HIGH-T06-01)
        const existingIdem = await client.query<{
          id: string;
          payment_transaction_id: string;
          status: string;
          currency: SupportedCurrency;
          amount_minor: string;
          affiliate_seconds_clawed_back: string;
        }>(
          `SELECT id, payment_transaction_id, status, currency, amount_minor, affiliate_seconds_clawed_back
             FROM public.payment_refunds
            WHERE idempotency_key = $1
            LIMIT 1`,
          [params.idempotencyKey],
        );
        if (existingIdem.rows[0]) {
          const er = existingIdem.rows[0];
          if (er.payment_transaction_id !== tx.id) {
            throw new AppError(
              409,
              'IDEMPOTENCY_KEY_PAYLOAD_MISMATCH',
              'Refund idempotency key was already used on another payment transaction.',
            );
          }
          return {
            idempotentReplay: true,
            refundId: er.id,
            status: er.status,
            currency: er.currency,
            amountMinor: Number(er.amount_minor),
            affiliateBaseSecondsClawedBack: Number(er.affiliate_seconds_clawed_back),
          };
        }

        if (tx.status !== 'SUCCEEDED') {
          throw new AppError(
            422,
            'TRANSACTION_NOT_REFUNDABLE',
            `Cannot refund transaction in status ${tx.status}.`,
          );
        }

        const existingRefunds = await client.query<{ total_refunded: string }>(
          `SELECT COALESCE(SUM(amount_minor), 0)::TEXT AS total_refunded
             FROM public.payment_refunds
            WHERE payment_transaction_id = $1 AND status IN ('SUCCEEDED', 'PENDING_MANUAL_SETTLEMENT', 'PROCESSING')`,
          [tx.id],
        );
        const alreadyRefunded = BigInt(existingRefunds.rows[0]?.total_refunded ?? '0');
        const originalAmount = BigInt(tx.amount_minor);
        const refundAmount =
          params.amountMinor !== undefined
            ? BigInt(params.amountMinor)
            : originalAmount - alreadyRefunded;

        if (refundAmount <= 0n || alreadyRefunded + refundAmount > originalAmount) {
          throw new AppError(
            422,
            'REFUND_AMOUNT_EXCEEDS_REMAINING',
            'Refund amount exceeds refundable transaction balance.',
          );
        }

        const adapter = this.providers.getAdapter(tx.provider_code);
        if (refundAmount < originalAmount && !adapter.capabilities.supportsPartialRefund) {
          throw new AppError(
            422,
            'PARTIAL_REFUND_NOT_SUPPORTED',
            `Provider ${tx.provider_code} does not support partial refunds.`,
          );
        }

        const gatewayRefund = await adapter.refundPayment({
          providerTransactionId: tx.provider_transaction_id,
          currency: tx.currency,
          amountMinor: refundAmount,
          reason: params.reason,
          idempotencyKey: params.idempotencyKey,
        });

        const refundResult = await this.applyVerifiedRefundInsidePrivilegedTx(client, {
          tx,
          refundAmountMinor: refundAmount,
          providerCode: tx.provider_code,
          providerRefundId: gatewayRefund.providerRefundId,
          idempotencyKey: params.idempotencyKey,
          reason: params.reason,
          refundStatus: gatewayRefund.status,
          approvedByUserId: params.adminUserId,
          requestId: params.requestId,
        });

        const auditRow = await appendAuditLog(client, {
          actorUserId: params.adminUserId,
          actorRole: params.adminRole,
          tenantUserId: tx.user_id,
          action: 'ADMIN_PAYMENT_REFUND_ISSUED',
          targetType: 'payment_refund',
          targetId: refundResult.refundId,
          reason: params.justification,
          afterState: {
            paymentTransactionId: tx.id,
            refundAmountMinor: Number(refundAmount),
            currency: tx.currency,
            refundStatus: gatewayRefund.status,
            affiliateSecondsClawedBack: Number(refundResult.clawedBackBaseSec),
          },
          ipAddress: params.ipAddress,
          userAgent: params.userAgent,
          requestId: params.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id, justification
           )
           VALUES ($1, $2, $3, $4, $5, 'PAYMENT_GOVERNANCE', 'ISSUE_REFUND', 'payment_refund', $6, $7)`,
          [
            uuidv7(),
            auditRow.id,
            params.adminUserId,
            params.adminRole,
            tx.user_id,
            refundResult.refundId,
            params.justification,
          ],
        );

        return {
          idempotentReplay: false,
          refundId: refundResult.refundId,
          status: gatewayRefund.status,
          currency: tx.currency,
          amountMinor: Number(refundAmount),
          affiliateBaseSecondsClawedBack: Number(refundResult.clawedBackBaseSec),
        };
      },
    );
  }

  private async applyVerifiedRefundInsidePrivilegedTx(
    client: pg.PoolClient,
    params: {
      tx: {
        id: string;
        user_id: string;
        order_id: string;
        subscription_id: string | null;
        currency: SupportedCurrency;
        amount_minor: string;
      };
      refundAmountMinor: bigint;
      providerCode: string;
      providerRefundId: string | null;
      idempotencyKey: string;
      reason: string;
      refundStatus: 'PENDING' | 'SUCCEEDED' | 'PENDING_MANUAL_SETTLEMENT';
      approvedByUserId: string | null;
      requestId: string;
    },
  ): Promise<{ refundId: string; clawedBackBaseSec: bigint }> {
    const invRes = await client.query<{ id: string }>(
      `SELECT id FROM public.invoices WHERE payment_transaction_id = $1 LIMIT 1`,
      [params.tx.id],
    );
    const invoiceId = invRes.rows[0]?.id ?? null;
    const refundId = uuidv7();

    const refIns = await client.query<{ id: string }>(
      `INSERT INTO public.payment_refunds (
         id, payment_transaction_id, invoice_id, user_id, approved_by_user_id,
         provider_code, provider_refund_id, idempotency_key, currency, amount_minor,
         reason, status, completed_at
       )
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::varchar, CASE WHEN $12::varchar = 'SUCCEEDED' THEN NOW() ELSE NULL END)
       ON CONFLICT (idempotency_key) DO NOTHING
       RETURNING id`,
      [
        refundId,
        params.tx.id,
        invoiceId,
        params.tx.user_id,
        params.approvedByUserId,
        params.providerCode,
        params.providerRefundId,
        params.idempotencyKey,
        params.tx.currency,
        params.refundAmountMinor.toString(),
        params.reason,
        params.refundStatus,
      ],
    );

    if (refIns.rowCount === 0) {
      const existing = await client.query<{ id: string; affiliate_seconds_clawed_back: string }>(
        `SELECT id, affiliate_seconds_clawed_back FROM public.payment_refunds WHERE idempotency_key = $1`,
        [params.idempotencyKey],
      );
      return {
        refundId: existing.rows[0]!.id,
        clawedBackBaseSec: BigInt(existing.rows[0]!.affiliate_seconds_clawed_back),
      };
    }

    const originalAmount = BigInt(params.tx.amount_minor);
    const clawedBackBaseSec = await this.affiliate.clawbackOnRefundInsidePrivilegedTx(client, {
      paymentTransactionId: params.tx.id,
      paymentRefundId: refundId,
      refundAmountMinor: params.refundAmountMinor,
      originalTransactionAmountMinor: originalAmount,
      requestId: params.requestId,
    });

    if (clawedBackBaseSec > 0n) {
      await client.query(
        `UPDATE public.payment_refunds SET affiliate_seconds_clawed_back = $2 WHERE id = $1`,
        [refundId, clawedBackBaseSec.toString()],
      );
    }

    if (params.refundStatus === 'SUCCEEDED' || params.refundStatus === 'PENDING_MANUAL_SETTLEMENT') {
      const sumRes = await client.query<{ total: string }>(
        `SELECT COALESCE(SUM(amount_minor), 0)::TEXT AS total
           FROM public.payment_refunds
          WHERE payment_transaction_id = $1 AND status IN ('SUCCEEDED', 'PENDING_MANUAL_SETTLEMENT')`,
        [params.tx.id],
      );
      const totalRefunded = BigInt(sumRes.rows[0]?.total ?? '0');

      if (totalRefunded >= originalAmount) {
        await client.query(
          `UPDATE public.payment_transactions SET status = 'REFUNDED' WHERE id = $1`,
          [params.tx.id],
        );
        await client.query(`UPDATE public.orders SET status = 'REFUNDED' WHERE id = $1`, [
          params.tx.order_id,
        ]);
        if (invoiceId) {
          await client.query(`UPDATE public.invoices SET status = 'REFUNDED' WHERE id = $1`, [
            invoiceId,
          ]);
        }
        if (params.tx.subscription_id) {
          const subRes = await client.query<{ status: string; current_period_end: Date }>(
            `SELECT status, current_period_end FROM public.subscriptions WHERE id = $1 FOR UPDATE`,
            [params.tx.subscription_id],
          );
          const sub = subRes.rows[0];
          if (sub && sub.status !== 'SUPERSEDED') {
            await client.query(
              `UPDATE public.subscriptions
                  SET status = 'REFUNDED',
                      auto_renew_authorized = FALSE
                WHERE id = $1`,
              [params.tx.subscription_id],
            );
            await client.query(
              `INSERT INTO public.subscription_events (
                 id, subscription_id, user_id, triggered_by_transaction_id,
                 event_type, from_status, to_status, period_end_before, period_end_after
               )
               VALUES ($1, $2, $3, $4, 'REFUND_REVOKED', $5, 'REFUNDED', $6, $6)`,
              [
                uuidv7(),
                params.tx.subscription_id,
                params.tx.user_id,
                params.tx.id,
                sub.status,
                sub.current_period_end,
              ],
            );
            await recompileEntitlementsAndLicenseInsideTx(
              client,
              params.tx.user_id,
              'REFUND_REVOKED',
            );
          }
        }
      }
    }

    return { refundId, clawedBackBaseSec };
  }

  public async cancelRecurringSubscription(
    userId: string,
    immediate: boolean,
    meta: RequestActorMeta,
  ) {
    const result = await withTenantContext(this.pool, userId, async ({ client }) => {
      const subRes = await client.query<{
        id: string;
        status: string;
        billing_model: string;
        current_period_end: Date;
        provider_subscription_ref: string | null;
        provider_code: string | null;
      }>(
        `SELECT s.id, s.status, s.billing_model, s.current_period_end,
                s.provider_subscription_ref, pv.code AS provider_code
           FROM public.subscriptions s
           LEFT JOIN public.payment_providers pv ON pv.id = s.payment_provider_id
          WHERE s.user_id = $1 AND s.status IN ('ACTIVE', 'PAST_DUE')
          FOR UPDATE OF s`,
        [userId],
      );
      const sub = subRes.rows[0];
      if (!sub) {
        throw new AppError(404, 'ACTIVE_SUBSCRIPTION_NOT_FOUND', 'No active subscription found.');
      }

      const nextStatus = immediate ? 'CANCELLED' : sub.status;
      await client.query(
        `UPDATE public.subscriptions
            SET auto_renew_authorized = FALSE,
                cancel_at_period_end = $2,
                status = $3,
                cancelled_at = COALESCE(cancelled_at, NOW())
          WHERE id = $1`,
        [sub.id, !immediate, nextStatus],
      );

      await client.query(
        `INSERT INTO public.subscription_events (
           id, subscription_id, user_id, event_type, from_status, to_status,
           period_end_before, period_end_after, metadata
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $8::jsonb)`,
        [
          uuidv7(),
          sub.id,
          userId,
          immediate ? 'CANCELLED_IMMEDIATELY' : 'CANCEL_AT_PERIOD_END_SCHEDULED',
          sub.status,
          nextStatus,
          sub.current_period_end,
          JSON.stringify({ immediate }),
        ],
      );

      if (immediate) {
        await recompileEntitlementsAndLicenseInsideTx(client, userId, 'SUBSCRIPTION_CANCELLED');
      }

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'SUBSCRIPTION_CANCELLED_BY_USER',
        targetType: 'subscription',
        targetId: sub.id,
        afterState: { immediate, status: nextStatus },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        subscriptionId: sub.id,
        status: nextStatus,
        cancelAtPeriodEnd: !immediate,
        currentPeriodEnd: sub.current_period_end.toISOString(),
        providerCode: sub.provider_code,
        providerSubscriptionRef: sub.provider_subscription_ref,
      };
    });

    if (result.providerCode && result.providerSubscriptionRef) {
      try {
        await this.providers
          .getAdapter(result.providerCode)
          .cancelRecurringPayment(result.providerSubscriptionRef);
      } catch {
        // Local auto_renew_authorized=FALSE already blocks local renewal
      }
    }

    return {
      subscriptionId: result.subscriptionId,
      status: result.status,
      cancelAtPeriodEnd: result.cancelAtPeriodEnd,
      currentPeriodEnd: result.currentPeriodEnd,
    };
  }

  public async sweepExpiredSubscriptions(requestId = `sweep-${uuidv7()}`): Promise<number> {
    return withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      const dueRes = await client.query<{
        id: string;
        user_id: string;
        status: string;
        current_period_end: Date;
      }>(
        `SELECT id, user_id, status, current_period_end
           FROM public.subscriptions
          WHERE (status = 'ACTIVE' AND current_period_end <= NOW())
             OR (status = 'PAST_DUE' AND (grace_period_ends_at IS NULL OR grace_period_ends_at <= NOW()))
          FOR UPDATE SKIP LOCKED`,
      );

      for (const sub of dueRes.rows) {
        await client.query(
          `UPDATE public.subscriptions
              SET status = 'EXPIRED',
                  auto_renew_authorized = FALSE,
                  expired_at = COALESCE(expired_at, NOW())
            WHERE id = $1`,
          [sub.id],
        );

        await client.query(
          `INSERT INTO public.subscription_events (
             id, subscription_id, user_id, event_type, from_status, to_status,
             period_end_before, period_end_after
           )
           VALUES ($1, $2, $3, 'SUBSCRIPTION_EXPIRED', $4, 'EXPIRED', $5, $5)`,
          [uuidv7(), sub.id, sub.user_id, sub.status, sub.current_period_end],
        );

        await recompileEntitlementsAndLicenseInsideTx(client, sub.user_id, 'SUBSCRIPTION_EXPIRED');

        await appendAuditLog(client, {
          actorUserId: null,
          actorRole: 'SYSTEM',
          tenantUserId: sub.user_id,
          action: 'SUBSCRIPTION_EXPIRED_SWEEP',
          targetType: 'subscription',
          targetId: sub.id,
          beforeState: { status: sub.status },
          afterState: { status: 'EXPIRED' },
          requestId,
        });
      }

      return dueRes.rowCount ?? 0;
    });
  }
}
