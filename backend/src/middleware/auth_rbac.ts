import type { NextFunction, Request, Response } from 'express';
import pg from 'pg';
import { AppError, asyncHandler } from '../common/errors.ts';
import { appendAuditLog } from '../db/audit.ts';
import { type DbTxContext, withTenantContext } from '../db/client.ts';
import { verifyAccessJwt } from '../security/crypto.ts';

export function requireAuth(pool: pg.Pool) {
  return asyncHandler(async (req: Request, _res: Response, next: NextFunction) => {
    const authHeader = req.header('authorization');
    if (!authHeader || !authHeader.startsWith('Bearer ')) {
      throw new AppError(401, 'AUTHENTICATION_REQUIRED', 'Bearer access token is required.');
    }

    const rawToken = authHeader.slice('Bearer '.length).trim();
    if (!rawToken) {
      throw new AppError(401, 'AUTHENTICATION_REQUIRED', 'Bearer access token is empty.');
    }

    const claims = verifyAccessJwt(rawToken);

    const principal = await withTenantContext(pool, claims.sub, async ({ client }) => {
      const userRes = await client.query<{
        id: string;
        email: string;
        status: string;
        entitlement_version: number;
      }>(
        `SELECT id, email, status, entitlement_version
           FROM public.users
          WHERE id = $1
          LIMIT 1`,
        [claims.sub],
      );

      const user = userRes.rows[0];
      if (!user) {
        throw new AppError(401, 'INVALID_SESSION', 'Authenticated user no longer exists.');
      }
      if (user.status === 'SUSPENDED') {
        throw new AppError(403, 'ACCOUNT_SUSPENDED', 'Your account has been suspended.');
      }
      if (user.status !== 'ACTIVE') {
        throw new AppError(403, 'ACCOUNT_NOT_ACTIVE', 'Account is not active.');
      }

      const sessRes = await client.query<{
        id: string;
        mfa_verified: boolean;
        revoked_at: Date | null;
        expires_at: Date;
      }>(
        `SELECT id, mfa_verified, revoked_at, expires_at
           FROM public.user_sessions
          WHERE id = $1 AND user_id = $2
          LIMIT 1`,
        [claims.sid, claims.sub],
      );

      const session = sessRes.rows[0];
      if (!session || session.revoked_at !== null || session.expires_at.getTime() <= Date.now()) {
        throw new AppError(401, 'SESSION_REVOKED', 'Session has expired or been revoked.');
      }

      const rolesRes = await client.query<{ role_code: string; perm_code: string | null }>(
        `SELECT r.code AS role_code, p.code AS perm_code
           FROM public.user_roles ur
           JOIN public.roles r ON r.id = ur.role_id
           LEFT JOIN public.role_permissions rp ON rp.role_id = r.id
           LEFT JOIN public.permissions p ON p.id = rp.permission_id
          WHERE ur.user_id = $1`,
        [claims.sub],
      );

      const roleSet = new Set<string>();
      const permSet = new Set<string>();
      for (const row of rolesRes.rows) {
        roleSet.add(row.role_code);
        if (row.perm_code) {
          permSet.add(row.perm_code);
        }
      }
      if (roleSet.size === 0) {
        roleSet.add('USER');
      }

      return {
        userId: user.id,
        email: user.email,
        sessionId: session.id,
        roles: [...roleSet],
        permissions: permSet,
        mfaVerified: Boolean(session.mfa_verified && claims.mfa),
        entitlementVersion: user.entitlement_version,
      };
    });

    req.auth = principal;
    req.withTenantDb = <T>(fn: (ctx: DbTxContext) => Promise<T>) =>
      withTenantContext(pool, principal.userId, fn);

    next();
  });
}

export function requireRole(pool: pg.Pool, ...allowedRoles: Array<'USER' | 'ADMIN' | 'SUPER_ADMIN'>) {
  return asyncHandler(async (req: Request, _res: Response, next: NextFunction) => {
    if (!req.auth) {
      throw new AppError(401, 'AUTHENTICATION_REQUIRED', 'Authentication is required.');
    }
    const auth = req.auth;
    const allowed = allowedRoles.some((role) => auth.roles.includes(role));
    if (!allowed) {
      await withTenantContext(pool, auth.userId, ({ client }) =>
        appendAuditLog(client, {
          actorUserId: auth.userId,
          actorRole: auth.roles[0] ?? 'USER',
          tenantUserId: auth.userId,
          action: 'RBAC_ROLE_DENIED',
          targetType: 'endpoint',
          targetId: `${req.method} ${req.baseUrl}${req.path}`,
          reason: `Required one of roles: ${allowedRoles.join(', ')}`,
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        }),
      );
      throw new AppError(403, 'FORBIDDEN_ROLE', 'You do not have permission to access this resource.');
    }
    next();
  });
}

export function requirePermission(pool: pg.Pool, ...requiredPermissions: string[]) {
  return asyncHandler(async (req: Request, _res: Response, next: NextFunction) => {
    if (!req.auth) {
      throw new AppError(401, 'AUTHENTICATION_REQUIRED', 'Authentication is required.');
    }
    const auth = req.auth;
    const hasAll = requiredPermissions.every((perm) => auth.permissions.has(perm));
    if (!hasAll) {
      await withTenantContext(pool, auth.userId, ({ client }) =>
        appendAuditLog(client, {
          actorUserId: auth.userId,
          actorRole: auth.roles[0] ?? 'USER',
          tenantUserId: auth.userId,
          action: 'RBAC_PERMISSION_DENIED',
          targetType: 'endpoint',
          targetId: `${req.method} ${req.baseUrl}${req.path}`,
          reason: `Missing required permission(s): ${requiredPermissions.join(', ')}`,
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        }),
      );
      throw new AppError(
        403,
        'FORBIDDEN_PERMISSION',
        'You do not have the required permission for this operation.',
      );
    }
    next();
  });
}

export function requireAdminMfa(pool: pg.Pool) {
  return asyncHandler(async (req: Request, _res: Response, next: NextFunction) => {
    if (!req.auth) {
      throw new AppError(401, 'AUTHENTICATION_REQUIRED', 'Authentication is required.');
    }
    if (!req.auth.mfaVerified) {
      const auth = req.auth;
      await withTenantContext(pool, auth.userId, ({ client }) =>
        appendAuditLog(client, {
          actorUserId: auth.userId,
          actorRole: auth.roles.includes('SUPER_ADMIN')
            ? 'SUPER_ADMIN'
            : (auth.roles[0] ?? 'ADMIN'),
          tenantUserId: auth.userId,
          action: 'ADMIN_MFA_REQUIRED_DENIED',
          targetType: 'endpoint',
          targetId: `${req.method} ${req.baseUrl}${req.path}`,
          reason: 'Admin access denied without active TOTP MFA verification',
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        }),
      );
      throw new AppError(
        403,
        'ADMIN_MFA_REQUIRED',
        'All administrative endpoints require an MFA-verified session (TOTP 2FA).',
      );
    }
    next();
  });
}
