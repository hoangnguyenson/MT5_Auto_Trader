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
import { LicensingService, type RequestMeta } from './licensing.service.ts';

const activateDeviceSchema = z.object({
  deviceLabel: z.string().trim().min(2).max(120),
  devicePublicKeyPem: z.string().trim().min(64).max(2048),
  hwidSignalHash: z
    .string()
    .trim()
    .toLowerCase()
    .regex(/^[0-9a-f]{64}$/),
  osVersion: z.string().trim().min(2).max(96),
  agentVersion: z.string().trim().min(3).max(32).default('3.0.0'),
  proofTimestampMs: z.number().int().positive(),
  proofNonce: z.string().trim().min(16).max(128),
  proofSignatureEd25519: z.string().trim().min(40).max(256),
  replaceDeviceId: z.string().uuid().optional(),
});

const validateDeviceSchema = z.object({
  deviceId: z.string().uuid(),
});

const deactivateDeviceSchema = z.object({
  deviceId: z.string().uuid(),
  reason: z.string().trim().min(2).max(160).optional(),
});

const adminRevokeLicenseSchema = z.object({
  reason: z.string().trim().min(3).max(255),
  justification: z.string().trim().min(5).max(500),
});

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

export function createLicensingRouter(pool: pg.Pool, licensing: LicensingService): Router {
  const router = Router();
  router.use(requireAuth(pool));

  router.get(
    '/me',
    requirePermission(pool, 'licenses:manage_own'),
    asyncHandler(async (req, res) => {
      const data = await licensing.getMyLicenseOverview(req.auth!.userId);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/activate',
    requirePermission(pool, 'licenses:manage_own'),
    rateLimitMiddleware({ scope: 'licenses:activate:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = activateDeviceSchema.parse(req.body);
      const data = await licensing.activateDevice(req.auth!.userId, body, extractMeta(req));
      res.status(201).json({ ok: true, data });
    }),
  );

  router.post(
    '/validate',
    requirePermission(pool, 'licenses:manage_own'),
    rateLimitMiddleware({ scope: 'licenses:validate:user', maxRequests: 60, windowMs: 60_000 }),
    asyncHandler(async (req, res) => {
      const body = validateDeviceSchema.parse(req.body);
      const data = await licensing.validateDeviceLicense(
        req.auth!.userId,
        body.deviceId,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/deactivate',
    requirePermission(pool, 'licenses:manage_own'),
    rateLimitMiddleware({
      scope: 'licenses:deactivate:user',
      maxRequests: 15,
      windowMs: 15 * 60_000,
    }),
    asyncHandler(async (req, res) => {
      const body = deactivateDeviceSchema.parse(req.body);
      const data = await licensing.deactivateDevice(
        req.auth!.userId,
        body.deviceId,
        body.reason,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}

export function createAdminLicensingRouter(pool: pg.Pool, licensing: LicensingService): Router {
  const router = Router();
  router.use(requireAuth(pool));
  router.use(requireRole(pool, 'ADMIN', 'SUPER_ADMIN'));
  router.use(requireAdminMfa(pool));

  router.post(
    '/licenses/:id/revoke',
    requirePermission(pool, 'admin:licenses:revoke'),
    asyncHandler(async (req, res) => {
      const licenseId = z.string().uuid().parse(req.params.id);
      const body = adminRevokeLicenseSchema.parse(req.body);
      const actorRole: PrivilegedActorRole = req.auth!.roles.includes('SUPER_ADMIN')
        ? 'SUPER_ADMIN'
        : 'ADMIN';

      const data = await licensing.adminRevokeLicense({
        adminUserId: req.auth!.userId,
        adminRole: actorRole,
        licenseId,
        reason: body.reason,
        justification: body.justification,
        meta: extractMeta(req),
      });
      res.status(200).json({ ok: true, data });
    }),
  );

  return router;
}
