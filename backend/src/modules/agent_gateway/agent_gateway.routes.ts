import { Router, type NextFunction, type Request, type Response } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { globalRateLimiter, rateLimitMiddleware } from '../../common/rate_limit.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withTenantContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import { verifyDeviceAccessJwt, verifyEd25519DeviceSignature } from '../../security/crypto.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import { assertZeroCredentialFields } from '../mt5/mt5.service.ts';
import {
  AGENT_CLOCK_SKEW_TOLERANCE_MS,
  AGENT_NONCE_TTL_MS,
  AgentGatewayService,
  type AuthenticatedAgentContext,
  buildAgentRequestCanonicalString,
  compareSemver,
} from './agent_gateway.service.ts';

declare global {
  namespace Express {
    interface Request {
      agentAuth?: AuthenticatedAgentContext;
    }
  }
}

const refreshDeviceSchema = z
  .object({
    refreshToken: z.string().trim().min(20).max(256),
  })
  .strict();

const verifyOwnershipSchema = z
  .object({
    mt5Login: z
      .string()
      .trim()
      .regex(/^\d{4,20}$/),
    brokerName: z.string().trim().min(2).max(96),
    brokerServer: z.string().trim().min(3).max(128),
    accountMode: z.enum(['DEMO', 'REAL']),
    accountCurrency: z.string().trim().min(3).max(10).default('USD'),
    balance: z.number().min(0),
    equity: z.number().min(0),
    isPropFirm: z.boolean().optional(),
    propFirmProfile: z.string().trim().min(2).max(32).optional(),
  })
  .strict();

const heartbeatSchema = z
  .object({
    mt5AccountId: z.string().uuid().optional(),
    engineState: z.string().trim().min(2).max(32),
    terminalRunning: z.boolean(),
    brokerConnected: z.boolean(),
    algoTradingEnabled: z.boolean().default(false),
    balance: z.number().optional(),
    equity: z.number().optional(),
    floatingPnl: z.number().optional(),
    dailyDdPct: z.number().min(0).max(100).optional(),
    overallDdPct: z.number().min(0).max(100).optional(),
    openBotPositions: z.number().int().min(0).max(500).optional(),
    latencyMs: z.number().int().min(0).max(60_000).optional(),
  })
  .strict();

const ingestEventsSchema = z
  .object({
    events: z
      .array(
        z
          .object({
            eventUuid: z.string().uuid(),
            mt5AccountId: z.string().uuid().optional(),
            eventType: z.string().trim().min(3).max(48),
            severity: z.enum(['INFO', 'WARN', 'ERROR', 'CRITICAL']).default('INFO'),
            clientOrderId: z.string().trim().max(32).optional(),
            mt5Ticket: z.number().int().nonnegative().optional(),
            mt5Retcode: z.number().int().optional(),
            summary: z.string().trim().min(2).max(255),
            payload: z.record(z.string(), z.unknown()).optional(),
            occurredAt: z.string().datetime(),
          })
          .strict(),
      )
      .min(1)
      .max(100),
  })
  .strict();

const ackJobSchema = z
  .object({
    enterValidating: z.boolean().optional().default(true),
  })
  .strict();

const completeJobSchema = z
  .object({
    status: z.enum(['SUCCEEDED', 'FAILED', 'UNKNOWN']),
    resultSummary: z.record(z.string(), z.unknown()).optional(),
    errorCode: z.string().trim().max(64).optional(),
    safeErrorMessage: z.string().trim().max(255).optional(),
  })
  .strict();

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

/**
 * Enforces 3-layer Cryptographic Agent Authentication (`AGENT_COMMUNICATION_PROTOCOL.md`):
 * 1. Short-lived `mt5-agent` Ed25519 JWT + live revocable `device_sessions`.
 * 2. `±60s` clock-skew window + `180s` single-use `(deviceId, nonce)` replay guard + SemVer check (`426 UPGRADE_REQUIRED`).
 * 3. Per-request Ed25519 signature over `METHOD\nPATH_WITH_QUERY\nX-Device-Id\nX-Timestamp\nX-Nonce\nSHA256(RAW_BODY)`.
 */
export function requireSignedAgentAuth(pool: pg.Pool) {
  return async (req: Request, _res: Response, next: NextFunction): Promise<void> => {
    try {
      const authHeader = req.header('authorization') ?? '';
      if (!authHeader.startsWith('Bearer ')) {
        throw new AppError(401, 'AGENT_AUTH_REQUIRED', 'Missing Bearer device access token.');
      }
      const token = authHeader.slice('Bearer '.length).trim();
      const claims = verifyDeviceAccessJwt(token);

      const xDeviceId = (req.header('x-device-id') ?? '').trim();
      const xTimestamp = (req.header('x-timestamp') ?? '').trim();
      const xNonce = (req.header('x-nonce') ?? '').trim();
      const xSignature = (req.header('x-signature-ed25519') ?? '').trim();
      const xAgentVersion = (req.header('x-agent-version') ?? '3.0.0').trim();
      const xHwidSignal = (req.header('x-hwid-signal') ?? '').trim().toLowerCase();

      if (!xDeviceId || xDeviceId !== claims.did) {
        throw new AppError(401, 'DEVICE_ID_MISMATCH', 'X-Device-Id does not match device token.');
      }

      const minVersion = process.env.MIN_SUPPORTED_AGENT_VERSION ?? '3.0.0';
      if (compareSemver(xAgentVersion, minVersion) < 0) {
        throw new AppError(
          426,
          'UPGRADE_REQUIRED',
          `Agent version ${xAgentVersion} is below minimum required version ${minVersion}.`,
          { minSupportedAgentVersion: minVersion, protocolVersion: 1 },
        );
      }

      const tsMs = Number.parseInt(xTimestamp, 10);
      const nowMs = Date.now();
      if (!Number.isFinite(tsMs) || Math.abs(nowMs - tsMs) > AGENT_CLOCK_SKEW_TOLERANCE_MS) {
        throw new AppError(
          401,
          'CLOCK_SKEW_EXCEEDED',
          'Agent request timestamp is outside the 60-second clock window.',
          { serverTimeIso: new Date(nowMs).toISOString() },
        );
      }

      if (
        !xNonce ||
        xNonce.length < 16 ||
        !globalRateLimiter.consumeNonceOnce(`agent:${xDeviceId}:${xNonce}`, AGENT_NONCE_TTL_MS)
      ) {
        throw new AppError(409, 'REPLAY_DETECTED', 'Agent request nonce has already been used.');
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
          hwid_signal_hash: string;
          session_revoked_at: Date | null;
          session_expires_at: Date | null;
          activation_status: string | null;
          license_id: string | null;
          agent_id: string | null;
        }>(
          `SELECT u.status AS user_status,
                  d.status AS device_status,
                  d.public_key_pem,
                  d.hwid_signal_hash,
                  ds.revoked_at AS session_revoked_at,
                  ds.expires_at AS session_expires_at,
                  la.status AS activation_status,
                  la.license_id,
                  a.id AS agent_id
             FROM public.users u
             JOIN public.devices d ON d.id = $2 AND d.user_id = u.id
             LEFT JOIN public.device_sessions ds ON ds.id = $3 AND ds.device_id = d.id AND ds.user_id = u.id
             LEFT JOIN public.license_activations la ON la.device_id = d.id AND la.user_id = u.id AND la.status = 'ACTIVE'
             LEFT JOIN public.agents a ON a.device_id = d.id AND a.user_id = u.id AND a.agent_instance_key = 'primary'
            WHERE u.id = $1`,
          [claims.sub, xDeviceId, claims.sid],
        );
        const row = res.rows[0];
        if (!row) {
          return { kind: 'NOT_FOUND' as const };
        }
        if (row.user_status !== 'ACTIVE') {
          return { kind: 'USER_SUSPENDED' as const };
        }
        if (
          row.device_status !== 'ACTIVE' ||
          row.activation_status !== 'ACTIVE' ||
          !row.license_id
        ) {
          return { kind: 'DEVICE_REVOKED' as const, deviceStatus: row.device_status };
        }
        if (
          !row.session_expires_at ||
          row.session_revoked_at !== null ||
          row.session_expires_at.getTime() <= Date.now()
        ) {
          return { kind: 'SESSION_REVOKED' as const };
        }

        const sigValid = verifyEd25519DeviceSignature({
          publicKeyPem: row.public_key_pem,
          canonicalMessage: canonical,
          signatureBase64: xSignature,
        });
        if (!sigValid) {
          return { kind: 'BAD_SIGNATURE' as const };
        }

        // Secondary clone detection signal: HWID drift under an active device keypair
        if (xHwidSignal && xHwidSignal !== row.hwid_signal_hash) {
          await client.query(
            `INSERT INTO public.device_events (id, device_id, user_id, license_id, event_type, ip_address, metadata)
             VALUES ($1, $2, $3, $4, 'CLONE_SUSPECTED_HWID_DRIFT', $5, $6::jsonb)`,
            [
              uuidv7(),
              xDeviceId,
              claims.sub,
              row.license_id,
              req.clientIp,
              JSON.stringify({ expectedHwidPrefix: row.hwid_signal_hash.slice(0, 12) }),
            ],
          );
          await appendAuditLog(client, {
            actorUserId: claims.sub,
            actorRole: 'USER',
            tenantUserId: claims.sub,
            action: 'DEVICE_CLONE_SUSPECTED_HWID_DRIFT',
            targetType: 'device',
            targetId: xDeviceId,
            ipAddress: req.clientIp,
            userAgent: req.clientUserAgent,
            requestId: req.requestId,
          });
        }

        if (!row.agent_id) {
          return { kind: 'AGENT_MISSING' as const };
        }

        return {
          kind: 'OK' as const,
          ctx: {
            userId: claims.sub,
            deviceId: xDeviceId,
            deviceSessionId: claims.sid,
            licenseId: row.license_id,
            agentId: row.agent_id,
            agentVersion: xAgentVersion,
          },
        };
      });

      if (outcome.kind === 'BAD_SIGNATURE') {
        throw new AppError(
          401,
          'INVALID_AGENT_SIGNATURE',
          'Ed25519 request signature verification failed.',
        );
      }
      if (outcome.kind === 'USER_SUSPENDED') {
        throw new AppError(403, 'ACCOUNT_SUSPENDED', 'Account is suspended or inactive.');
      }
      if (outcome.kind === 'DEVICE_REVOKED') {
        throw new AppError(
          403,
          'DEVICE_REVOKED_OR_DEACTIVATED',
          `Device is ${outcome.deviceStatus} or lacks an active license slot.`,
        );
      }
      if (outcome.kind === 'SESSION_REVOKED') {
        throw new AppError(401, 'DEVICE_SESSION_REVOKED', 'Device session has been revoked.');
      }
      if (outcome.kind !== 'OK') {
        throw new AppError(401, 'AGENT_AUTH_INVALID', 'Agent authentication failed.');
      }

      req.agentAuth = outcome.ctx;
      next();
    } catch (err) {
      next(err);
    }
  };
}

export function createAgentGatewayRouter(pool: pg.Pool, gateway: AgentGatewayService): Router {
  const router = Router();

  router.post(
    '/token/refresh',
    rateLimitMiddleware({ scope: 'agent:refresh:ip', maxRequests: 30, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = refreshDeviceSchema.parse(req.body);
      const data = await gateway.refreshDeviceSession({
        deviceIdHeader: (req.header('x-device-id') ?? '').trim(),
        timestampHeader: (req.header('x-timestamp') ?? '').trim(),
        nonceHeader: (req.header('x-nonce') ?? '').trim(),
        signatureHeader: (req.header('x-signature-ed25519') ?? '').trim(),
        method: req.method,
        pathWithQuery: req.originalUrl,
        rawBody: req.rawBody ?? Buffer.alloc(0),
        rawRefreshToken: body.refreshToken,
        meta: extractMeta(req),
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  // All subsequent routes require full 3-layer Ed25519 signed Agent authentication
  router.use(requireSignedAgentAuth(pool));

  router.post(
    '/mt5/verify-ownership',
    rateLimitMiddleware({ scope: 'agent:mt5verify:ip', maxRequests: 20, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const body = verifyOwnershipSchema.parse(req.body);
      const data = await gateway.verifyMt5AccountOwnershipFromAgent(
        req.agentAuth!,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/poll',
    rateLimitMiddleware({ scope: 'agent:poll:ip', maxRequests: 180, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const data = await gateway.pollForAgent(req.agentAuth!, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/heartbeat',
    rateLimitMiddleware({ scope: 'agent:heartbeat:ip', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const body = heartbeatSchema.parse(req.body);
      const data = await gateway.recordHeartbeat(req.agentAuth!, body, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/events',
    rateLimitMiddleware({ scope: 'agent:events:ip', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const body = ingestEventsSchema.parse(req.body);
      const data = await gateway.ingestAgentEvents(req.agentAuth!, body.events);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:id/ack',
    rateLimitMiddleware({ scope: 'agent:job:ack:dev', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const jobId = z.string().uuid().parse(req.params.id);
      const body = ackJobSchema.parse(req.body ?? {});
      const data = await gateway.acknowledgeJob(req.agentAuth!, jobId, body.enterValidating);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:id/start',
    rateLimitMiddleware({ scope: 'agent:job:start:dev', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const jobId = z.string().uuid().parse(req.params.id);
      const data = await gateway.claimJobStartCas(req.agentAuth!, jobId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/jobs/:id/complete',
    rateLimitMiddleware({ scope: 'agent:job:complete:dev', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      assertZeroCredentialFields(req.body);
      const jobId = z.string().uuid().parse(req.params.id);
      const body = completeJobSchema.parse(req.body);
      const data = await gateway.completeOrReportUnknownJob(
        req.agentAuth!,
        jobId,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}
