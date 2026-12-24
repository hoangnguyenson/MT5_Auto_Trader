import { Router, type Request } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import {
  requireAdminMfa,
  requireAuth,
  requireRole,
} from '../../middleware/auth_rbac.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import {
  assertZeroCommodityCredentialFields,
  CANONICAL_COMMODITY_JOB_TYPES,
  type CommodityService,
} from './commodity.service.ts';

function getReqMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp ?? req.ip ?? '127.0.0.1',
    userAgent: req.clientUserAgent ?? req.header('user-agent') ?? 'unknown',
    requestId: req.requestId ?? 'req-unknown',
  };
}

const registerAccountSchema = z
  .object({
    providerCode: z.string().min(2).max(32).optional(),
    memberCode: z.string().max(32).optional(),
    externalAccountId: z.string().min(2).max(64),
    accountMode: z.enum(['PAPER', 'DEMO', 'LIVE']).optional(),
    currency: z.enum(['VND', 'USD']).optional(),
    fxRateUsdVnd: z.number().positive().max(100_000).optional(),
    initialEquityVnd: z.number().nonnegative().max(1_000_000_000_000),
    localVaultSecretRef: z.string().max(128).optional(),
  })
  .strict();

const updateRiskSchema = z
  .object({
    riskPerTradePct: z.number().min(0.1).max(2.0).optional(),
    dailyLossLimitPct: z.number().min(0.5).max(10.0).optional(),
    maxDrawdownPct: z.number().min(1.0).max(25.0).optional(),
    maxSimultaneousPositions: z.number().int().min(1).max(10).optional(),
    dynamicNanoDownshiftEnabled: z.boolean().optional(),
  })
  .strict();

const simulateRoutingSchema = z
  .object({
    symbol: z.string().min(2).max(32),
    requestedQty: z.number().int().min(1).max(500),
    asOfIso: z.string().optional(),
  })
  .strict();

const killSwitchSchema = z
  .object({
    latched: z.boolean(),
    emergencyClose: z.boolean().optional(),
    reason: z.string().max(200).optional(),
  })
  .strict();

const submitJobSchema = z
  .object({
    accountId: z.string().uuid(),
    jobType: z.enum(CANONICAL_COMMODITY_JOB_TYPES),
    idempotencyKey: z.string().min(8).max(128),
    payload: z.record(z.string(), z.unknown()).optional(),
  })
  .strict();

const adminAdvisorySchema = z
  .object({
    targetUserId: z.string().uuid(),
    accountId: z.string().uuid(),
    approvedSymbols: z.array(z.string().min(2).max(32)).min(1),
    maxLotsPerSymbol: z.record(z.string(), z.number().int().min(1).max(200)),
    advisorNotes: z.string().min(5).max(2000),
    justification: z.string().min(5).max(500),
  })
  .strict();

export function createCommodityRouter(pool: pg.Pool, service: CommodityService): Router {
  const router = Router();

  router.get(
    '/catalog',
    rateLimitMiddleware({ scope: 'commodity:catalog:ip', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (_req, res) => {
      const data = await service.getPublicCatalog();
      res.status(200).json({ ok: true, data });
    }),
  );

  router.use(requireAuth(pool));

  router.get(
    '/overview',
    asyncHandler(async (req, res) => {
      const data = await service.getTenantOverview(req.auth!.userId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/accounts',
    rateLimitMiddleware({ scope: 'commodity:accounts:write', maxRequests: 30, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = registerAccountSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid Commodity account payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.registerCommodityAccount(
        req.auth!.userId,
        parsed.data,
        getReqMeta(req),
      );
      res.status(201).json({ ok: true, data });
    }),
  );

  router.patch(
    '/accounts/:accountId/risk-profile',
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = updateRiskSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid risk profile payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.updateRiskProfile(
        req.auth!.userId,
        String(req.params.accountId),
        parsed.data,
        getReqMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/accounts/:accountId/simulate-routing',
    asyncHandler(async (req, res) => {
      const parsed = simulateRoutingSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid routing simulation payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.simulateOrderRouting(
        req.auth!.userId,
        String(req.params.accountId),
        parsed.data,
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/accounts/:accountId/advisory/:profileId/confirm',
    asyncHandler(async (req, res) => {
      const data = await service.confirmBespokeAdvisoryProfile(
        req.auth!.userId,
        String(req.params.accountId),
        String(req.params.profileId),
        getReqMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/accounts/:accountId/kill-switch',
    asyncHandler(async (req, res) => {
      const parsed = killSwitchSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid Kill-Switch payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.triggerKillSwitch(
        req.auth!.userId,
        String(req.params.accountId),
        parsed.data,
        getReqMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs',
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = submitJobSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid Commodity job payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.submitControlJob(
        req.auth!.userId,
        parsed.data,
        getReqMeta(req),
      );
      res.status(data.idempotentReplay ? 200 : 201).json({ ok: true, data });
    }),
  );

  return router;
}

export function createAdminCommodityRouter(pool: pg.Pool, service: CommodityService): Router {
  const router = Router();

  router.use(requireAuth(pool));
  router.use(requireRole(pool, 'ADMIN', 'SUPER_ADMIN'));
  router.use(requireAdminMfa(pool));

  router.get(
    '/commodity/overview',
    asyncHandler(async (req, res) => {
      const role = req.auth!.roles.includes('SUPER_ADMIN') ? 'SUPER_ADMIN' : 'ADMIN';
      const data = await service.getAdminCommodityOverview(req.auth!.userId, role);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/commodity/advisory-profiles',
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = adminAdvisorySchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid Bespoke Advisory payload.', {
          issues: parsed.error.issues,
        });
      }
      const role = req.auth!.roles.includes('SUPER_ADMIN') ? 'SUPER_ADMIN' : 'ADMIN';
      const data = await service.publishAdminBespokeAdvisoryProfile(
        req.auth!.userId,
        role,
        parsed.data,
        getReqMeta(req),
      );
      res.status(201).json({ ok: true, data });
    }),
  );

  return router;
}
