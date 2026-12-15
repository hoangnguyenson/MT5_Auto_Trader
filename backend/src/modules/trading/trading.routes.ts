import { Router, type Request } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { asyncHandler } from '../../common/errors.ts';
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
import type { RequestMeta } from '../licensing/licensing.service.ts';
import { assertZeroCredentialFields } from '../mt5/mt5.service.ts';
import { CANONICAL_JOB_TYPES, TradingJobService } from './trading.service.ts';

const submitJobSchema = z
  .object({
    mt5AccountId: z.string().uuid(),
    jobType: z.enum(CANONICAL_JOB_TYPES),
    idempotencyKey: z.string().trim().min(8).max(128),
    payload: z.record(z.string(), z.unknown()).optional(),
    ttlSeconds: z.number().int().min(30).max(3600).optional(),
  })
  .strict();

const killSwitchSchema = z
  .object({
    mt5AccountId: z.string().uuid().optional(),
    action: z.enum(['ACTIVATE', 'UNLATCH']).optional().default('ACTIVATE'),
    scope: z
      .enum(['BOT_POSITIONS_ONLY', 'ALL_ACCOUNT_POSITIONS'])
      .optional()
      .default('BOT_POSITIONS_ONLY'),
    confirmFlattenAll: z.boolean().optional(),
    reason: z.string().trim().min(3).max(240).optional(),
  })
  .strict();

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

export function createTradingRouter(pool: pg.Pool, tradingService: TradingJobService): Router {
  const router = Router();
  router.use(requireAuth(pool));

  router.get(
    '/jobs',
    requirePermission(pool, 'trading:control_own'),
    asyncHandler(async (req, res) => {
      const data = await tradingService.listMyJobs(req.auth!.userId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs',
    requirePermission(pool, 'trading:control_own'),
    rateLimitMiddleware({ scope: 'trading:jobs:user', maxRequests: 30, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const body = submitJobSchema.parse(req.body);
      const data = await tradingService.submitJob(req.auth!.userId, body, extractMeta(req));
      res.status(data.idempotentReplay ? 200 : 201).json({ ok: true, data });
    }),
  );

  router.get(
    '/jobs/:id',
    requirePermission(pool, 'trading:control_own'),
    asyncHandler(async (req, res) => {
      const jobId = z.string().uuid().parse(req.params.id);
      const data = await tradingService.getJobDetail(req.auth!.userId, jobId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:id/cancel',
    requirePermission(pool, 'trading:control_own'),
    asyncHandler(async (req, res) => {
      const jobId = z.string().uuid().parse(req.params.id);
      const data = await tradingService.cancelJob(req.auth!.userId, jobId, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/kill-switch',
    requirePermission(pool, 'trading:control_own'),
    rateLimitMiddleware({ scope: 'trading:killswitch:user', maxRequests: 20, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = killSwitchSchema.parse(req.body ?? {});
      const data = await tradingService.triggerOrUnlatchKillSwitch(
        req.auth!.userId,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/history',
    requirePermission(pool, 'trading:control_own'),
    asyncHandler(async (req, res) => {
      const data = await tradingService.getTradingHistory(req.auth!.userId);
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}

export function createAdminTradingRouter(pool: pg.Pool, tradingService: TradingJobService): Router {
  const router = Router();
  router.use(requireAuth(pool));
  router.use(requireRole(pool, 'ADMIN', 'SUPER_ADMIN'));
  router.use(requireAdminMfa(pool));

  router.post(
    '/trading/sweep-timed-out-jobs',
    requirePermission(pool, 'admin:trading:safety'),
    asyncHandler(async (req, res) => {
      const justification = z
        .object({ justification: z.string().trim().min(5).max(500) })
        .parse(req.body).justification;
      const actorRole: PrivilegedActorRole = req.auth!.roles.includes('SUPER_ADMIN')
        ? 'SUPER_ADMIN'
        : 'ADMIN';

      const counts = await tradingService.sweepTimedOutJobs();

      await withPrivilegedContext(pool, actorRole, req.auth!.userId, async ({ client }) => {
        const auditRow = await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole,
          tenantUserId: null,
          action: 'ADMIN_TRIGGERED_JOB_TIMEOUT_SWEEP',
          targetType: 'system_job',
          targetId: 'execution_job_timeout_sweeper',
          reason: justification,
          afterState: counts,
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role,
             action_category, action_code, target_entity, target_entity_id, justification
           )
           VALUES ($1, $2, $3, $4, 'TRADING_SAFETY', 'SWEEP_TIMED_OUT_JOBS', 'system_job', 'execution_job_timeout_sweeper', $5)`,
          [uuidv7(), auditRow.id, req.auth!.userId, actorRole, justification],
        );
      });

      res.status(200).json({ ok: true, data: counts });
    }),
  );

  return router;
}
