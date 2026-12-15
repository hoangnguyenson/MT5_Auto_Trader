import { Router, type Request } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import { requireAuth, requirePermission } from '../../middleware/auth_rbac.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import { assertZeroCredentialFields, Mt5AccountService } from './mt5.service.ts';

const registerMt5Schema = z
  .object({
    mt5Login: z
      .string()
      .trim()
      .regex(/^\d{4,20}$/, 'MT5 login must be 4-20 numeric digits'),
    brokerName: z.string().trim().min(2).max(96),
    brokerServer: z.string().trim().min(3).max(128),
    accountMode: z.enum(['DEMO', 'REAL']),
    accountCurrency: z.string().trim().min(3).max(10).optional(),
    isPropFirm: z.boolean().optional(),
    propFirmProfile: z.string().trim().min(2).max(32).optional(),
  })
  .strict();

const updateConfigSchema = z
  .object({
    strategyMethod: z.string().trim().min(3).max(64).optional(),
    entryTimeframe: z.enum(['M1', 'M5', 'M15', 'M30', 'H1', 'H4']).optional(),
    symbols: z.array(z.string().trim().min(3).max(20)).min(1).max(32).optional(),
    riskPerTradePct: z.number().min(0.1).max(5.0).optional(),
    maxLotCap: z.number().min(0.01).max(100.0).optional(),
    maxOpenTrades: z.number().int().min(1).max(20).optional(),
    maxDailyDdPct: z.number().min(0.5).max(30.0).optional(),
    maxTotalDdPct: z.number().min(1.0).max(50.0).optional(),
    killSwitchScope: z.enum(['BOT_POSITIONS_ONLY', 'ALL_ACCOUNT_POSITIONS']).optional(),
    parametersJson: z.record(z.string(), z.unknown()).optional(),
  })
  .strict();

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

export function createMt5Router(pool: pg.Pool, mt5Service: Mt5AccountService): Router {
  const router = Router();
  router.use(requireAuth(pool));

  router.post(
    '/accounts',
    requirePermission(pool, 'mt5:manage_own'),
    rateLimitMiddleware({ scope: 'mt5:register:user', maxRequests: 15, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const body = registerMt5Schema.parse(req.body);
      const data = await mt5Service.registerMt5Account(req.auth!.userId, body, extractMeta(req));
      res.status(201).json({ ok: true, data });
    }),
  );

  router.get(
    '/accounts',
    requirePermission(pool, 'mt5:manage_own'),
    asyncHandler(async (req, res) => {
      const data = await mt5Service.listMyMt5Accounts(req.auth!.userId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/accounts/:id',
    requirePermission(pool, 'mt5:manage_own'),
    asyncHandler(async (req, res) => {
      const accountId = z.string().uuid().parse(req.params.id);
      const data = await mt5Service.getMt5AccountDetail(req.auth!.userId, accountId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.get(
    '/accounts/:id/status',
    requirePermission(pool, 'mt5:manage_own'),
    asyncHandler(async (req, res) => {
      const accountId = z.string().uuid().parse(req.params.id);
      const data = await mt5Service.getMt5AccountDetail(req.auth!.userId, accountId);
      res.status(200).json({
        ok: true,
        data: {
          id: data.account.id,
          status: data.account.status,
          connectionState: data.account.connection_state,
          isAgentLive: data.isAgentLive,
          latestBalance: data.account.latest_balance,
          latestEquity: data.account.latest_equity,
          floatingPnl: data.account.floating_pnl,
          dailyDdPct: data.account.daily_dd_pct,
          overallDdPct: data.account.overall_dd_pct,
          openBotPositions: data.account.open_bot_positions,
          autoTradeEnabled: data.account.auto_trade_enabled,
          killSwitchLatched: data.account.kill_switch_latched,
          lastSyncedAt: data.account.last_synced_at,
        },
      });
    }),
  );

  router.patch(
    '/accounts/:id/config',
    requirePermission(pool, 'trading:control_own'),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const accountId = z.string().uuid().parse(req.params.id);
      const body = updateConfigSchema.parse(req.body);
      const data = await mt5Service.updateTradingConfiguration(
        req.auth!.userId,
        accountId,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/accounts/:id/connect',
    requirePermission(pool, 'mt5:manage_own'),
    asyncHandler(async (req, res) => {
      const accountId = z.string().uuid().parse(req.params.id);
      const data = await mt5Service.requestConnectMt5Account(
        req.auth!.userId,
        accountId,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/accounts/:id/disconnect',
    requirePermission(pool, 'mt5:manage_own'),
    asyncHandler(async (req, res) => {
      const accountId = z.string().uuid().parse(req.params.id);
      const data = await mt5Service.disconnectMt5Account(
        req.auth!.userId,
        accountId,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.delete(
    '/accounts/:id',
    requirePermission(pool, 'mt5:manage_own'),
    asyncHandler(async (req, res) => {
      const accountId = z.string().uuid().parse(req.params.id);
      const data = await mt5Service.unbindMt5Account(
        req.auth!.userId,
        accountId,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}
