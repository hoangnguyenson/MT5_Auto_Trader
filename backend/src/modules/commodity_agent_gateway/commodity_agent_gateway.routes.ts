import { Router, type NextFunction, type Request, type Response } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { globalRateLimiter } from '../../common/rate_limit.ts';
import { withTenantContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import { verifyDeviceAccessJwt, verifyEd25519DeviceSignature } from '../../security/crypto.ts';
import {
  AGENT_CLOCK_SKEW_TOLERANCE_MS,
  AGENT_NONCE_TTL_MS,
  buildAgentRequestCanonicalString,
} from '../agent_gateway/agent_gateway.service.ts';
import { assertZeroCommodityCredentialFields } from '../commodity/commodity.service.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import {
  type AuthenticatedCommodityAgentContext,
  CommodityAgentGatewayService,
} from './commodity_agent_gateway.service.ts';

declare global {
  namespace Express {
    interface Request {
      commodityAgentAuth?: AuthenticatedCommodityAgentContext;
    }
  }
}

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp ?? req.ip ?? '127.0.0.1',
    userAgent: req.clientUserAgent ?? req.header('user-agent') ?? 'commodity-agent',
    requestId: req.requestId ?? 'req-cmdty-agent',
  };
}

export function requireSignedCommodityAgentAuth(pool: pg.Pool) {
  return async (req: Request, _res: Response, next: NextFunction): Promise<void> => {
    try {
      const authHeader = req.header('authorization') ?? '';
      if (!authHeader.startsWith('Bearer ')) {
        throw new AppError(401, 'AGENT_AUTH_REQUIRED', 'Missing Bearer device access token.');
      }
      const token = authHeader.slice('Bearer '.length).trim();
      const claims = verifyDeviceAccessJwt(token, Math.floor(Date.now() / 1000), 'commodity-agent');

      const xDeviceId = (req.header('x-device-id') ?? '').trim();
      const xTimestamp = (req.header('x-timestamp') ?? '').trim();
      const xNonce = (req.header('x-nonce') ?? '').trim();
      const xSignature = (req.header('x-signature-ed25519') ?? '').trim();
      const xAgentVersion = (req.header('x-agent-version') ?? '1.0.0').trim();

      if (!xDeviceId || xDeviceId !== claims.did) {
        throw new AppError(401, 'DEVICE_ID_MISMATCH', 'X-Device-Id does not match device token.');
      }

      const tsMs = Number.parseInt(xTimestamp, 10);
      const nowMs = Date.now();
      if (!Number.isFinite(tsMs) || Math.abs(nowMs - tsMs) > AGENT_CLOCK_SKEW_TOLERANCE_MS) {
        throw new AppError(
          401,
          'CLOCK_SKEW_EXCEEDED',
          'Commodity Agent request timestamp is outside the 60-second clock window.',
          { serverTimeIso: new Date(nowMs).toISOString() },
        );
      }

      if (
        !xNonce ||
        xNonce.length < 16 ||
        !globalRateLimiter.consumeNonceOnce(`cmdty-agent:${xDeviceId}:${xNonce}`, AGENT_NONCE_TTL_MS)
      ) {
        throw new AppError(409, 'REPLAY_DETECTED', 'Commodity Agent request nonce already used.');
      }

      if (!xSignature) {
        throw new AppError(401, 'AGENT_SIGNATURE_MISSING', 'Missing X-Signature-Ed25519 header.');
      }

      const canonical = buildAgentRequestCanonicalString({
        method: req.method,
        pathWithQuery: req.originalUrl,
        deviceId: xDeviceId,
        timestampMs: tsMs,
        nonce: xNonce,
        rawBody: req.rawBody ?? Buffer.alloc(0),
      });

      const outcome = await withTenantContext(pool, claims.sub, async ({ client }) => {
        const res = await client.query<{
          user_status: string;
          device_status: string;
          public_key_pem: string;
          session_revoked_at: Date | null;
          session_expires_at: Date | null;
          activation_id: string | null;
          activation_status: string | null;
          license_id: string | null;
          commodity_agent_id: string | null;
        }>(
          `SELECT u.status AS user_status,
                  d.status AS device_status,
                  d.public_key_pem,
                  ds.revoked_at AS session_revoked_at,
                  ds.expires_at AS session_expires_at,
                  la.id AS activation_id,
                  la.status AS activation_status,
                  la.license_id,
                  ca.id AS commodity_agent_id
             FROM public.users u
             JOIN public.devices d ON d.id = $2 AND d.user_id = u.id
             LEFT JOIN public.device_sessions ds ON ds.id = $3 AND ds.device_id = d.id AND ds.user_id = u.id
             LEFT JOIN public.license_activations la ON la.device_id = d.id AND la.user_id = u.id AND la.status = 'ACTIVE'
             LEFT JOIN public.commodity_agents ca ON ca.device_id = d.id AND ca.user_id = u.id AND ca.agent_instance_key = 'commodity_primary'
            WHERE u.id = $1`,
          [claims.sub, xDeviceId, claims.sid],
        );

        const row = res.rows[0];
        if (!row) return { kind: 'NOT_FOUND' as const };
        if (row.user_status !== 'ACTIVE') return { kind: 'USER_SUSPENDED' as const };
        if (
          row.device_status !== 'ACTIVE' ||
          row.activation_status !== 'ACTIVE' ||
          !row.license_id ||
          !row.activation_id
        ) {
          return { kind: 'DEVICE_REVOKED' as const };
        }
        if (
          !row.session_expires_at ||
          row.session_revoked_at !== null ||
          row.session_expires_at.getTime() <= Date.now()
        ) {
          return { kind: 'SESSION_INVALID' as const };
        }
        if (
          !verifyEd25519DeviceSignature({
            publicKeyPem: row.public_key_pem,
            canonicalMessage: canonical,
            signatureBase64: xSignature,
          })
        ) {
          return { kind: 'BAD_SIGNATURE' as const };
        }

        let agentId = row.commodity_agent_id;
        if (!agentId) {
          agentId = uuidv7();
          await client.query(
            `INSERT INTO public.commodity_agents (
               id, user_id, device_id, license_activation_id,
               agent_instance_key, agent_version, connector_code,
               paper_mode_only, status, last_heartbeat_at
             )
             VALUES ($1, $2, $3, $4, 'commodity_primary', $5, 'PAPER_SIM', TRUE, 'ONLINE', NOW())
             ON CONFLICT (device_id, agent_instance_key) DO UPDATE
               SET agent_version = EXCLUDED.agent_version
             RETURNING id`,
            [agentId, claims.sub, xDeviceId, row.activation_id, xAgentVersion],
          );
        }

        return {
          kind: 'OK' as const,
          ctx: {
            userId: claims.sub,
            deviceId: xDeviceId,
            deviceSessionId: claims.sid,
            licenseId: row.license_id,
            licenseActivationId: row.activation_id,
            commodityAgentId: agentId,
            agentVersion: xAgentVersion,
          },
        };
      });

      if (outcome.kind === 'BAD_SIGNATURE') {
        throw new AppError(401, 'INVALID_AGENT_SIGNATURE', 'Ed25519 request signature invalid.');
      }
      if (outcome.kind === 'USER_SUSPENDED') {
        throw new AppError(403, 'ACCOUNT_SUSPENDED', 'Account is suspended.');
      }
      if (outcome.kind === 'DEVICE_REVOKED') {
        throw new AppError(403, 'DEVICE_REVOKED_OR_DEACTIVATED', 'Device activation revoked.');
      }
      if (outcome.kind !== 'OK') {
        throw new AppError(401, 'INVALID_DEVICE_SESSION', 'Device session expired or revoked.');
      }

      req.commodityAgentAuth = outcome.ctx;
      next();
    } catch (err) {
      next(err);
    }
  };
}

const refreshSchema = z.object({ refreshToken: z.string().trim().min(20).max(256) }).strict();

const verifyAccountSchema = z
  .object({
    providerCode: z.string().min(2).max(32).optional(),
    memberCode: z.string().max(32).optional(),
    externalAccountId: z.string().min(2).max(64),
    accountMode: z.enum(['PAPER', 'DEMO', 'LIVE']).default('PAPER'),
    currency: z.enum(['VND', 'USD']).default('VND'),
    fxRateUsdVnd: z.number().positive().default(25850),
    balance: z.number().nonnegative(),
    equity: z.number().nonnegative(),
    marginUsed: z.number().nonnegative().default(0),
    marginAvailable: z.number().nonnegative().default(0),
  })
  .strict();

const heartbeatSchema = z
  .object({
    accountId: z.string().uuid().optional(),
    engineState: z.string().min(2).max(32),
    brokerConnected: z.boolean(),
    feedLatencyMs: z.number().int().min(0).optional(),
    orderLatencyMs: z.number().int().min(0).optional(),
    reconciliationDriftCount: z.number().int().min(0).optional(),
    balance: z.number().optional(),
    equity: z.number().optional(),
    equityVnd: z.number().optional(),
    marginUsed: z.number().optional(),
    marginAvailable: z.number().optional(),
    exposureVnd: z.number().optional(),
    marginRatioPct: z.number().optional(),
    drawdownPct: z.number().optional(),
  })
  .strict();

const syncStateSchema = z
  .object({
    accountId: z.string().uuid(),
    orders: z
      .array(
        z.object({
          clientOrderId: z.string().min(1).max(64),
          externalOrderId: z.string().max(96).optional(),
          symbol: z.string().min(2).max(32),
          side: z.enum(['BUY', 'SELL']),
          type: z.enum(['MARKET', 'LIMIT', 'STOP', 'STOP_LIMIT']),
          qty: z.number().int().min(1),
          filledQty: z.number().int().min(0).optional(),
          price: z.string().optional(),
          status: z.string().min(2).max(24),
          rejectReason: z.string().max(255).optional(),
        }),
      )
      .optional(),
    fills: z
      .array(
        z.object({
          clientOrderId: z.string().min(1).max(64),
          externalExecutionId: z.string().min(1).max(96),
          qty: z.number().int().min(1),
          price: z.string(),
          fee: z.string().optional(),
          executedAt: z.string(),
        }),
      )
      .optional(),
    positions: z
      .array(
        z.object({
          symbol: z.string().min(2).max(32),
          side: z.enum(['LONG', 'SHORT', 'FLAT']),
          qty: z.number().int().min(0),
          avgPrice: z.string(),
          unrealizedPnlVnd: z.string().optional(),
        }),
      )
      .optional(),
    events: z
      .array(
        z.object({
          eventUuid: z.string().uuid(),
          clientOrderId: z.string().max(64).optional(),
          eventType: z.string().min(2).max(48),
          brokerEventId: z.string().max(96).optional(),
          payload: z.record(z.string(), z.unknown()).optional(),
        }),
      )
      .optional(),
  })
  .strict();

const completeJobSchema = z
  .object({
    status: z.enum(['SUCCEEDED', 'FAILED', 'UNKNOWN']),
    resultSummary: z.record(z.string(), z.unknown()).optional(),
    errorCode: z.string().max(64).optional(),
    safeErrorMessage: z.string().max(255).optional(),
  })
  .strict();

export function createCommodityAgentGatewayRouter(
  pool: pg.Pool,
  service: CommodityAgentGatewayService,
): Router {
  const router = Router();

  router.post(
    '/token/refresh',
    asyncHandler(async (req, res) => {
      const parsed = refreshSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid refreshToken payload.');
      }
      const data = await service.refreshCommodityDeviceSession({
        deviceIdHeader: (req.header('x-device-id') ?? '').trim(),
        timestampHeader: (req.header('x-timestamp') ?? '').trim(),
        nonceHeader: (req.header('x-nonce') ?? '').trim(),
        signatureHeader: (req.header('x-signature-ed25519') ?? '').trim(),
        method: req.method,
        pathWithQuery: req.originalUrl,
        rawBody: req.rawBody ?? Buffer.alloc(0),
        rawRefreshToken: parsed.data.refreshToken,
        meta: extractMeta(req),
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  router.use(requireSignedCommodityAgentAuth(pool));

  router.post(
    '/accounts/verify-ownership',
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = verifyAccountSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid Commodity account verification payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.verifyCommodityAccountFromAgent(
        req.commodityAgentAuth!,
        parsed.data,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/poll',
    asyncHandler(async (req, res) => {
      const data = await service.pollForCommodityAgent(req.commodityAgentAuth!, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/heartbeat',
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = heartbeatSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid heartbeat payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.recordHeartbeatAndSnapshots(req.commodityAgentAuth!, parsed.data);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/sync/state',
    asyncHandler(async (req, res) => {
      assertZeroCommodityCredentialFields(req.body);
      const parsed = syncStateSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid state sync payload.', {
          issues: parsed.error.issues,
        });
      }
      const data = await service.syncAgentExecutionState(req.commodityAgentAuth!, parsed.data);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:jobId/ack',
    asyncHandler(async (req, res) => {
      const data = await service.transitionCommodityJob(
        req.commodityAgentAuth!,
        String(req.params.jobId),
        'ACK',
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:jobId/start',
    asyncHandler(async (req, res) => {
      const data = await service.transitionCommodityJob(
        req.commodityAgentAuth!,
        String(req.params.jobId),
        'START',
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:jobId/complete',
    asyncHandler(async (req, res) => {
      const parsed = completeJobSchema.safeParse(req.body);
      if (!parsed.success) {
        throw new AppError(400, 'VALIDATION_ERROR', 'Invalid job completion payload.');
      }
      const data = await service.transitionCommodityJob(
        req.commodityAgentAuth!,
        String(req.params.jobId),
        'COMPLETE',
        parsed.data,
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}
