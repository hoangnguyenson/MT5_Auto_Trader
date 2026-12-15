import { Router, type Request } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import type { PrivilegedActorRole } from '../../db/client.ts';
import {
  requireAdminMfa,
  requireAuth,
  requirePermission,
  requireRole,
} from '../../middleware/auth_rbac.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import { AdminService } from './admin.service.ts';

const justificationFields = {
  justification: z
    .string()
    .trim()
    .min(5, 'Administrative justification must be at least 5 characters.')
    .max(500),
  ticketReference: z.string().trim().max(64).optional(),
};

const grantSubscriptionSchema = z
  .object({
    targetUserId: z.string().uuid(),
    planCode: z.enum(['FREE', 'BASIC', 'PRO']),
    durationDays: z.number().int().min(1).max(730),
    currency: z.enum(['VND', 'USD']).optional(),
    ...justificationFields,
  })
  .strict();

const adjustSubscriptionSchema = z
  .object({
    action: z.enum([
      'CHANGE_PLAN',
      'EXTEND_EXPIRY',
      'CANCEL_SUBSCRIPTION',
      'EXPIRE_NOW',
      'SUSPEND_SUBSCRIPTION',
      'REACTIVATE_SUBSCRIPTION',
    ]),
    planCode: z.enum(['FREE', 'BASIC', 'PRO']).optional(),
    extendDays: z.number().int().min(1).max(730).optional(),
    ...justificationFields,
  })
  .strict();

const sweepJustificationSchema = z
  .object({
    ...justificationFields,
  })
  .strict();

const issueLicenseSchema = z
  .object({
    targetUserId: z.string().uuid(),
    unrevokeIfRevoked: z.boolean().optional().default(false),
    ...justificationFields,
  })
  .strict();

const updateSafetyLimitsSchema = z
  .object({
    globalTradingEnabled: z.boolean().optional(),
    maxLotCapCeiling: z.number().min(0.01).max(100.0).optional(),
    maxOpenPositionsCeiling: z.number().int().min(1).max(20).optional(),
    maxRiskPerTradePctCeiling: z.number().min(0.1).max(5.0).optional(),
    maxDailyLossPctCeiling: z.number().min(0.5).max(30.0).optional(),
    maxTotalDdPctCeiling: z.number().min(1.0).max(50.0).optional(),
    maxConcurrentJobsPerAccount: z.number().int().min(1).max(20).optional(),
    ...justificationFields,
  })
  .strict();

const safeReleaseDownloadUrlSchema = z
  .string()
  .trim()
  .max(512)
  .refine(
    (val) => {
      if (val === '/api/v1/releases/download-installer') return true;
      try {
        const parsed = new URL(val);
        return parsed.protocol === 'https:';
      } catch {
        return false;
      }
    },
    {
      message:
        'downloadUrl must be an https:// URL or /api/v1/releases/download-installer.',
    },
  );

const publishReleaseSchema = z
  .object({
    version: z
      .string()
      .trim()
      .regex(/^\d+\.\d+\.\d+(-[a-zA-Z0-9.]+)?$/, 'version must be valid SemVer (e.g. 3.0.1)'),
    minProtocolVersion: z.number().int().min(1).max(100).optional(),
    downloadUrl: safeReleaseDownloadUrlSchema,
    sha256Checksum: z
      .string()
      .trim()
      .toLowerCase()
      .regex(/^[0-9a-f]{64}$/),
    sizeBytes: z.number().int().positive(),
    ed25519Signature: z.string().trim().min(40).max(512),
    releaseNotes: z.string().trim().min(3).max(4000),
    isMandatory: z.boolean().optional(),
    ...justificationFields,
  })
  .strict();

function resolveAdminActorRole(roles: string[]): PrivilegedActorRole {
  return roles.includes('SUPER_ADMIN') ? 'SUPER_ADMIN' : 'ADMIN';
}

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

export function createAdminDashboardRouter(pool: pg.Pool, adminService: AdminService): Router {
  const router = Router();
  router.use(requireAuth(pool));
  router.use(requireRole(pool, 'ADMIN', 'SUPER_ADMIN'));
  router.use(requireAdminMfa(pool));
  router.use(
    rateLimitMiddleware({ scope: 'admin:api:user', maxRequests: 120, windowMs: 60_000 }),
  );

  router.get(
    '/dashboard/summary',
    requirePermission(pool, 'admin:dashboard:read'),
    asyncHandler(async (req, res) => {
      const data = await adminService.getDashboardSummary(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/users/:id',
    requirePermission(pool, 'admin:users:read'),
    asyncHandler(async (req, res) => {
      const targetUserId = z.string().uuid().parse(req.params.id);
      const data = await adminService.getUserInspectionDetail(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        targetUserId,
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/subscriptions',
    requirePermission(pool, 'admin:subscriptions:read'),
    asyncHandler(async (req, res) => {
      const data = await adminService.listSubscriptions(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        {
          status: typeof req.query.status === 'string' ? req.query.status : undefined,
          q: typeof req.query.q === 'string' ? req.query.q : undefined,
          limit: req.query.limit ? Number(req.query.limit) : undefined,
        },
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/subscriptions/grant',
    requirePermission(pool, 'admin:subscriptions:adjust'),
    rateLimitMiddleware({ scope: 'admin:subs:grant:user', maxRequests: 30, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = grantSubscriptionSchema.parse(req.body);
      const data = await adminService.grantSubscription(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        body,
        extractMeta(req),
      );
      res.status(201).json({ ok: true, data });
    }),
  );

  router.post(
    '/subscriptions/:id/adjust',
    requirePermission(pool, 'admin:subscriptions:adjust'),
    rateLimitMiddleware({ scope: 'admin:subs:adjust:user', maxRequests: 30, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const subscriptionId = z.string().uuid().parse(req.params.id);
      const body = adjustSubscriptionSchema.parse(req.body);
      const data = await adminService.adjustSubscription(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        subscriptionId,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/subscriptions/sweep-expirations',
    requirePermission(pool, 'admin:subscriptions:adjust'),
    asyncHandler(async (req, res) => {
      const body = sweepJustificationSchema.parse(req.body);
      const data = await adminService.sweepSubscriptionExpirationsAudited(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        body.justification,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/payments',
    requirePermission(pool, 'admin:payments:read'),
    asyncHandler(async (req, res) => {
      const data = await adminService.listPayments(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        {
          status: typeof req.query.status === 'string' ? req.query.status : undefined,
          providerCode:
            typeof req.query.providerCode === 'string' ? req.query.providerCode : undefined,
          q: typeof req.query.q === 'string' ? req.query.q : undefined,
          limit: req.query.limit ? Number(req.query.limit) : undefined,
        },
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/webhooks',
    requirePermission(pool, 'admin:payments:read'),
    asyncHandler(async (req, res) => {
      const data = await adminService.listWebhookEvents(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        {
          processingStatus:
            typeof req.query.processingStatus === 'string'
              ? req.query.processingStatus
              : undefined,
          providerCode:
            typeof req.query.providerCode === 'string' ? req.query.providerCode : undefined,
          limit: req.query.limit ? Number(req.query.limit) : undefined,
        },
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/licenses',
    requirePermission(pool, 'admin:licenses:read'),
    asyncHandler(async (req, res) => {
      const data = await adminService.listLicenses(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        {
          status: typeof req.query.status === 'string' ? req.query.status : undefined,
          q: typeof req.query.q === 'string' ? req.query.q : undefined,
          limit: req.query.limit ? Number(req.query.limit) : undefined,
        },
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/licenses/issue',
    requirePermission(pool, 'admin:licenses:revoke'),
    rateLimitMiddleware({ scope: 'admin:licenses:issue:user', maxRequests: 20, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = issueLicenseSchema.parse(req.body);
      const data = await adminService.issueOrResetUserLicense(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/mt5/overview',
    requirePermission(pool, 'admin:mt5:read'),
    asyncHandler(async (req, res) => {
      const limit = req.query.limit ? Number(req.query.limit) : 50;
      const data = await adminService.getMt5AndJobsOverview(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        limit,
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/system/health',
    requirePermission(pool, 'admin:dashboard:read'),
    asyncHandler(async (req, res) => {
      const data = await adminService.getSystemHealth(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/system/safety-limits',
    requirePermission(pool, 'admin:dashboard:read'),
    asyncHandler(async (_req, res) => {
      const data = await adminService.getSafetyLimits();
      res.status(200).json({ ok: true, data });
    }),
  );

  router.put(
    '/system/safety-limits',
    requirePermission(pool, 'admin:trading:safety'),
    rateLimitMiddleware({ scope: 'admin:safety:update:user', maxRequests: 15, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = updateSafetyLimitsSchema.parse(req.body);
      const data = await adminService.updateSafetyLimits(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/audit-logs',
    requirePermission(pool, 'admin:audit:read'),
    asyncHandler(async (req, res) => {
      const targetUserId =
        typeof req.query.targetUserId === 'string' && req.query.targetUserId.trim()
          ? z.string().uuid().parse(req.query.targetUserId.trim())
          : undefined;
      const data = await adminService.listAuditLogs(
        req.auth!.userId,
        resolveAdminActorRole(req.auth!.roles),
        {
          action: typeof req.query.action === 'string' ? req.query.action : undefined,
          actorRole: typeof req.query.actorRole === 'string' ? req.query.actorRole : undefined,
          targetUserId,
          limit: req.query.limit ? Number(req.query.limit) : undefined,
        },
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/releases',
    requireRole(pool, 'SUPER_ADMIN'),
    requirePermission(pool, 'admin:releases:publish'),
    rateLimitMiddleware({ scope: 'admin:releases:publish:user', maxRequests: 10, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = publishReleaseSchema.parse(req.body);
      const data = await adminService.publishAgentRelease(
        req.auth!.userId,
        body,
        extractMeta(req),
      );
      res.status(201).json({ ok: true, data });
    }),
  );

  return router;
}
