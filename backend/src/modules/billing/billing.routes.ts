import { Router, type Request } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { type PrivilegedActorRole, withPrivilegedContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import {
  requireAdminMfa,
  requireAuth,
  requirePermission,
  requireRole,
} from '../../middleware/auth_rbac.ts';
import { enforceWallClockSubscriptionExpiryInsideTx } from '../entitlements/entitlement.service.ts';
import type { PaymentProviderCode, SupportedCurrency } from '../payments/adapter.interface.ts';
import { BillingService, type RequestActorMeta } from './billing.service.ts';

const currencyQuerySchema = z.enum(['VND', 'USD']).optional();

const checkoutBodySchema = z.object({
  skuCode: z.string().trim().min(3).max(32),
  providerCode: z
    .string()
    .trim()
    .toUpperCase()
    .pipe(z.enum(['STRIPE', 'PAYPAL', 'MOMO', 'VNPAY', 'SEPAY_VIETQR', 'SANDBOX_SIM'])),
  idempotencyKey: z.string().trim().min(8).max(128),
  billingCountry: z
    .string()
    .trim()
    .toUpperCase()
    .regex(/^[A-Z]{2}$/)
    .optional(),
  recurringConsent: z.boolean().optional().default(false),
  successRedirectUrl: z.string().trim().min(10).max(512).optional(),
  cancelRedirectUrl: z.string().trim().min(10).max(512).optional(),
});

const cancelSubSchema = z.object({
  immediate: z.boolean().optional().default(false),
});

const redeemAffiliateSchema = z.object({
  redeemBaseSeconds: z.number().int().positive().optional(),
  targetPlanCode: z.enum(['BASIC', 'PRO']).optional(),
});

const adminRefundBodySchema = z.object({
  amountMinor: z.number().int().positive().optional(),
  reason: z.string().trim().min(3).max(255),
  idempotencyKey: z.string().trim().min(8).max(128),
  justification: z.string().trim().min(5).max(500),
});

function extractMeta(req: Request): RequestActorMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

export function createPlansRouter(billing: BillingService): Router {
  const router = Router();
  router.use(rateLimitMiddleware({ scope: 'plans:catalog:ip', maxRequests: 120, windowMs: 60_000 }));

  router.get(
    '/',
    asyncHandler(async (req, res) => {
      const currency =
        typeof req.query.currency === 'string'
          ? currencyQuerySchema.parse(req.query.currency.trim().toUpperCase())
          : undefined;
      const catalog = await billing.listPublicCatalog(currency as SupportedCurrency | undefined);
      res.status(200).json({ ok: true, data: catalog });
    }),
  );

  router.get(
    '/:idOrCode',
    asyncHandler(async (req, res) => {
      const target = String(req.params.idOrCode ?? '').trim();
      const catalog = await billing.listPublicCatalog();
      const found = catalog.plans.find(
        (p) => p.id === target || p.code.toUpperCase() === target.toUpperCase(),
      );
      if (!found) {
        throw new AppError(404, 'PLAN_NOT_FOUND', 'Subscription plan not found.');
      }
      res.status(200).json({ ok: true, data: { plan: found } });
    }),
  );

  return router;
}

export function createSubscriptionsRouter(pool: pg.Pool, billing: BillingService): Router {
  const router = Router();
  router.use(requireAuth(pool));

  router.get(
    '/me',
    requirePermission(pool, 'subscriptions:read'),
    asyncHandler(async (req, res) => {
      const data = await req.withTenantDb!(async ({ client }) => {
        // Lazily enforce wall-clock expiry so stale can_execute_new_trades=true snapshots are never returned (MED-T06-01)
        await enforceWallClockSubscriptionExpiryInsideTx(client, req.auth!.userId);

        const subRes = await client.query(
          `SELECT s.id, p.code AS plan_code, p.name AS plan_name, s.billing_model,
                  s.status, s.currency, s.auto_renew_authorized, s.cancel_at_period_end,
                  s.current_period_start, s.current_period_end, s.grace_period_ends_at,
                  s.cancelled_at, s.expired_at, pv.code AS provider_code
             FROM public.subscriptions s
             JOIN public.plans p ON p.id = s.plan_id
             LEFT JOIN public.payment_providers pv ON pv.id = s.payment_provider_id
            WHERE s.user_id = $1
            ORDER BY
              CASE WHEN s.status IN ('ACTIVE', 'PAST_DUE') THEN 0 ELSE 1 END ASC,
              s.updated_at DESC
            LIMIT 1`,
          [req.auth!.userId],
        );

        const entRes = await client.query(
          `SELECT entitlement_version, effective_status, can_execute_new_trades,
                  allow_demo_mt5, allow_real_mt5, max_demo_mt5_accounts, max_real_mt5_accounts,
                  max_activated_devices, max_execution_agents, max_lot_size,
                  allowed_strategies, allowed_categories, allow_ai_18d,
                  allow_prop_firm_shield, max_backtest_days, support_tier,
                  compiled_features, valid_from, valid_until
             FROM public.subscription_entitlement_snapshots
            WHERE user_id = $1 AND is_current = TRUE
            LIMIT 1`,
          [req.auth!.userId],
        );

        const licRes = await client.query(
          `SELECT id, license_code, status, max_devices, expires_at
             FROM public.licenses
            WHERE user_id = $1 AND is_primary = TRUE
            LIMIT 1`,
          [req.auth!.userId],
        );

        return {
          subscription: subRes.rows[0] ?? null,
          entitlements: entRes.rows[0] ?? null,
          primaryLicense: licRes.rows[0] ?? null,
        };
      });

      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/history',
    requirePermission(pool, 'subscriptions:read'),
    asyncHandler(async (req, res) => {
      const data = await req.withTenantDb!(async ({ client }) => {
        const subs = await client.query(
          `SELECT s.id, p.code AS plan_code, s.billing_model, s.status, s.currency,
                  s.auto_renew_authorized, s.current_period_start, s.current_period_end,
                  s.superseded_by_subscription_id, s.created_at
             FROM public.subscriptions s
             JOIN public.plans p ON p.id = s.plan_id
            WHERE s.user_id = $1
            ORDER BY s.created_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        const events = await client.query(
          `SELECT id, subscription_id, event_type, from_status, to_status,
                  period_end_before, period_end_after, metadata, created_at
             FROM public.subscription_events
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT 100`,
          [req.auth!.userId],
        );
        return { subscriptions: subs.rows, events: events.rows };
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/trial',
    requirePermission(pool, 'subscriptions:checkout'),
    rateLimitMiddleware({ scope: 'subs:trial:user', maxRequests: 5, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const data = await billing.activateFreeTrial(req.auth!.userId, extractMeta(req));
      res.status(201).json({ ok: true, data });
    }),
  );

  router.post(
    '/checkout',
    requirePermission(pool, 'subscriptions:checkout'),
    rateLimitMiddleware({ scope: 'subs:checkout:user', maxRequests: 15, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = checkoutBodySchema.parse(req.body);
      const data = await billing.createCheckout(
        req.auth!.userId,
        req.auth!.email,
        {
          skuCode: body.skuCode,
          providerCode: body.providerCode as PaymentProviderCode,
          idempotencyKey: body.idempotencyKey,
          billingCountry: body.billingCountry,
          recurringConsent: body.recurringConsent,
          successRedirectUrl: body.successRedirectUrl,
          cancelRedirectUrl: body.cancelRedirectUrl,
        },
        extractMeta(req),
      );
      res.status(data.idempotentReplay ? 200 : 201).json({ ok: true, data });
    }),
  );

  router.post(
    '/cancel',
    requirePermission(pool, 'subscriptions:cancel'),
    rateLimitMiddleware({ scope: 'subs:cancel:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = cancelSubSchema.parse(req.body ?? {});
      const data = await billing.cancelRecurringSubscription(
        req.auth!.userId,
        body.immediate,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}

export function createPaymentsRouter(pool: pg.Pool, billing: BillingService): Router {
  const router = Router();

  router.post(
    '/webhook/:provider',
    rateLimitMiddleware({ scope: 'payments:webhook:ip', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      if (!req.rawBody || req.rawBody.length === 0) {
        throw new AppError(400, 'WEBHOOK_EMPTY_BODY', 'Raw webhook body is required.');
      }
      const data = await billing.processProviderWebhook({
        providerParam: String(req.params.provider ?? ''),
        rawBody: req.rawBody,
        headers: req.headers,
        requestId: req.requestId,
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/history',
    requireAuth(pool),
    requirePermission(pool, 'payments:read'),
    asyncHandler(async (req, res) => {
      const data = await req.withTenantDb!(async ({ client }) => {
        const orders = await client.query(
          `SELECT id, order_number, order_type, billing_model, currency,
                  total_amount_minor, status, created_at
             FROM public.orders
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        const transactions = await client.query(
          `SELECT id, order_id, subscription_id, provider_code, provider_transaction_id,
                  currency, amount_minor, status, paid_at, created_at
             FROM public.payment_transactions
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        const invoices = await client.query(
          `SELECT id, invoice_number, order_id, payment_transaction_id, currency,
                  total_minor, status, line_items, issued_at
             FROM public.invoices
            WHERE user_id = $1
            ORDER BY issued_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        const refunds = await client.query(
          `SELECT id, payment_transaction_id, provider_code, currency, amount_minor,
                  status, reason, affiliate_seconds_clawed_back, created_at, completed_at
             FROM public.payment_refunds
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        return {
          orders: orders.rows,
          transactions: transactions.rows,
          invoices: invoices.rows,
          refunds: refunds.rows,
        };
      });

      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}

export function createAffiliateRouter(pool: pg.Pool, billing: BillingService): Router {
  const router = Router();
  router.use(requireAuth(pool));

  router.get(
    '/me',
    requirePermission(pool, 'profile:read'),
    asyncHandler(async (req, res) => {
      const data = await req.withTenantDb!(async ({ client }) => {
        const prof = await client.query<{
          referral_code: string;
          affiliate_extension_seconds_available: string;
        }>(
          `SELECT referral_code, affiliate_extension_seconds_available
             FROM public.user_profiles
            WHERE user_id = $1`,
          [req.auth!.userId],
        );
        const events = await client.query(
          `SELECT id, event_type, delta_base_seconds, applied_extension_seconds,
                  balance_after_base_seconds, target_subscription_id, metadata, created_at
             FROM public.affiliate_credit_events
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        return {
          policy: 'TIME_EXTENSION_ONLY_NON_WITHDRAWABLE',
          commissionRatePct: 15,
          referralCode: prof.rows[0]?.referral_code ?? '',
          availableBaseSeconds: Number(
            prof.rows[0]?.affiliate_extension_seconds_available ?? '0',
          ),
          events: events.rows,
        };
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/extend-time',
    requirePermission(pool, 'affiliate:redeem'),
    rateLimitMiddleware({ scope: 'affiliate:redeem:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = redeemAffiliateSchema.parse(req.body ?? {});
      const data = await billing.affiliate.redeemTimeExtension({
        userId: req.auth!.userId,
        redeemBaseSeconds: body.redeemBaseSeconds,
        targetPlanCode: body.targetPlanCode,
        ipAddress: req.clientIp,
        userAgent: req.clientUserAgent,
        requestId: req.requestId,
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post('/withdraw', (_req, _res, next) => {
    next(
      new AppError(
        403,
        'AFFILIATE_CASH_WITHDRAWAL_PROHIBITED',
        '15% affiliate rewards are strictly non-withdrawable and may only be redeemed to extend software usage duration.',
      ),
    );
  });

  return router;
}

export function createAdminBillingRouter(pool: pg.Pool, billing: BillingService): Router {
  const router = Router();
  router.use(requireAuth(pool));
  router.use(requireRole(pool, 'ADMIN', 'SUPER_ADMIN'));
  router.use(requireAdminMfa(pool));

  router.post(
    '/payments/:txId/refund',
    requirePermission(pool, 'admin:payments:refund'),
    asyncHandler(async (req, res) => {
      const txId = z.string().uuid().parse(req.params.txId);
      const body = adminRefundBodySchema.parse(req.body);
      const actorRole: PrivilegedActorRole = req.auth!.roles.includes('SUPER_ADMIN')
        ? 'SUPER_ADMIN'
        : 'ADMIN';

      const data = await billing.adminRefundTransaction({
        adminUserId: req.auth!.userId,
        adminRole: actorRole,
        paymentTransactionId: txId,
        amountMinor: body.amountMinor,
        reason: body.reason,
        idempotencyKey: body.idempotencyKey,
        justification: body.justification,
        ipAddress: req.clientIp,
        userAgent: req.clientUserAgent,
        requestId: req.requestId,
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/subscriptions/sweep-expired',
    requirePermission(pool, 'admin:subscriptions:adjust'),
    asyncHandler(async (req, res) => {
      const justification = z
        .object({ justification: z.string().trim().min(5).max(500) })
        .parse(req.body).justification;
      const actorRole: PrivilegedActorRole = req.auth!.roles.includes('SUPER_ADMIN')
        ? 'SUPER_ADMIN'
        : 'ADMIN';

      const sweptCount = await billing.sweepExpiredSubscriptions(req.requestId);

      await withPrivilegedContext(pool, actorRole, req.auth!.userId, async ({ client }) => {
        const auditRow = await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole,
          tenantUserId: null,
          action: 'ADMIN_TRIGGERED_EXPIRATION_SWEEP',
          targetType: 'system_job',
          targetId: 'subscription_expiry_sweeper',
          reason: justification,
          afterState: { sweptCount },
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });
        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role,
             action_category, action_code, target_entity, target_entity_id, justification
           )
           VALUES ($1, $2, $3, $4, 'SUBSCRIPTION_GOVERNANCE', 'SWEEP_EXPIRED', 'system_job', 'subscription_expiry_sweeper', $5)`,
          [uuidv7(), auditRow.id, req.auth!.userId, actorRole, justification],
        );
      });

      res.status(200).json({ ok: true, data: { sweptCount } });
    }),
  );

  return router;
}
