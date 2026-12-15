import { Router } from 'express';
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
import { recompileEntitlementsAndLicenseInsideTx } from '../entitlements/entitlement.service.ts';

const adminJustificationSchema = z.object({
  justification: z
    .string()
    .trim()
    .min(5, 'Administrative justification must be at least 5 characters.')
    .max(500),
  ticketReference: z.string().trim().max(64).optional(),
});

const assignRoleSchema = adminJustificationSchema.extend({
  roleCode: z.enum(['USER', 'ADMIN', 'SUPER_ADMIN']),
});

const uuidParamSchema = z.string().uuid();
const roleParamSchema = z.enum(['USER', 'ADMIN', 'SUPER_ADMIN']);

function resolveAdminActorRole(roles: string[]): PrivilegedActorRole {
  return roles.includes('SUPER_ADMIN') ? 'SUPER_ADMIN' : 'ADMIN';
}

function escapeSqlLikeWildcards(input: string): string {
  return input.replace(/[\\%_]/g, (ch) => `\\${ch}`);
}

export function createRbacAdminRouter(pool: pg.Pool): Router {
  const router = Router();
  router.use(requireAuth(pool));
  router.use(requireRole(pool, 'ADMIN', 'SUPER_ADMIN'));
  // Enforce active TOTP MFA across ALL /api/v1/admin/* reads and mutations (HIGH-T05-01)
  router.use(requireAdminMfa(pool));
  router.use(
    rateLimitMiddleware({ scope: 'admin:rbac:user', maxRequests: 120, windowMs: 60_000 }),
  );

  router.get(
    '/users',
    requirePermission(pool, 'admin:users:read'),
    asyncHandler(async (req, res) => {
      const rawSearch = typeof req.query.q === 'string' ? req.query.q.trim().toLowerCase() : '';
      const escapedSearch = escapeSqlLikeWildcards(rawSearch);
      const limit = Math.min(100, Math.max(1, Number(req.query.limit ?? 50) || 50));
      const actorRole = resolveAdminActorRole(req.auth!.roles);

      const users = await withPrivilegedContext(
        pool,
        actorRole,
        req.auth!.userId,
        async ({ client }) => {
          const rows = await client.query<{
            id: string;
            email: string;
            status: string;
            totp_enabled: boolean;
            email_verified_at: Date | null;
            last_login_at: Date | null;
            created_at: Date;
            full_name: string | null;
            country_code: string | null;
            preferred_currency: string | null;
            roles: string[];
          }>(
            `SELECT u.id, u.email, u.status, u.totp_enabled, u.email_verified_at,
                    u.last_login_at, u.created_at,
                    p.full_name, p.country_code, p.preferred_currency,
                    COALESCE(array_agg(r.code ORDER BY r.code) FILTER (WHERE r.code IS NOT NULL), ARRAY['USER']::varchar[]) AS roles
               FROM public.users u
               LEFT JOIN public.user_profiles p ON p.user_id = u.id
               LEFT JOIN public.user_roles ur ON ur.user_id = u.id
               LEFT JOIN public.roles r ON r.id = ur.role_id
              WHERE ($1 = '' OR u.email LIKE '%' || $1 || '%' ESCAPE '\' OR lower(COALESCE(p.full_name, '')) LIKE '%' || $1 || '%' ESCAPE '\')
              GROUP BY u.id, p.full_name, p.country_code, p.preferred_currency
              ORDER BY u.created_at DESC
              LIMIT $2`,
            [escapedSearch, limit],
          );
          return rows.rows;
        },
      );

      res.status(200).json({ ok: true, data: { users } });
    }),
  );

  router.post(
    '/users/:id/suspend',
    requirePermission(pool, 'admin:users:suspend'),
    asyncHandler(async (req, res) => {
      const targetUserId = uuidParamSchema.parse(req.params.id);
      const body = adminJustificationSchema.parse(req.body);
      const actorRole = resolveAdminActorRole(req.auth!.roles);

      if (targetUserId === req.auth!.userId) {
        throw new AppError(400, 'CANNOT_SUSPEND_SELF', 'Administrators cannot suspend their own account.');
      }

      await withPrivilegedContext(pool, actorRole, req.auth!.userId, async ({ client }) => {
        const targetRes = await client.query<{ status: string }>(
          `SELECT status FROM public.users WHERE id = $1 FOR UPDATE`,
          [targetUserId],
        );
        const target = targetRes.rows[0];
        if (!target) {
          throw new AppError(404, 'USER_NOT_FOUND', 'Target user not found.');
        }

        const targetRolesRes = await client.query<{ code: string }>(
          `SELECT r.code
             FROM public.user_roles ur
             JOIN public.roles r ON r.id = ur.role_id
            WHERE ur.user_id = $1`,
          [targetUserId],
        );
        const targetIsSuperAdmin = targetRolesRes.rows.some((r) => r.code === 'SUPER_ADMIN');
        if (targetIsSuperAdmin && actorRole !== 'SUPER_ADMIN') {
          throw new AppError(
            403,
            'FORBIDDEN_TARGET_PRIVILEGE',
            'Only a SUPER_ADMIN may suspend another SUPER_ADMIN account.',
          );
        }

        if (targetIsSuperAdmin) {
          const activeSupers = await client.query<{ id: string }>(
            `SELECT u.id
               FROM public.user_roles ur
               JOIN public.roles r ON r.id = ur.role_id
               JOIN public.users u ON u.id = ur.user_id
              WHERE r.code = 'SUPER_ADMIN' AND u.status = 'ACTIVE'
              FOR UPDATE OF u`,
          );
          if (activeSupers.rows.filter((r) => r.id !== targetUserId).length === 0) {
            throw new AppError(
              409,
              'LAST_SUPER_ADMIN_PROTECTED',
              'Cannot suspend the last active Super Administrator.',
            );
          }
        }

        await client.query(`UPDATE public.users SET status = 'SUSPENDED' WHERE id = $1`, [
          targetUserId,
        ]);
        await client.query(
          `UPDATE public.user_sessions
              SET revoked_at = NOW(), revoke_reason = 'ADMIN_SUSPENDED'
            WHERE user_id = $1 AND revoked_at IS NULL`,
          [targetUserId],
        );
        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(), revoke_reason = 'ADMIN_SUSPENDED'
            WHERE user_id = $1 AND revoked_at IS NULL`,
          [targetUserId],
        );
        await client.query(
          `UPDATE public.desktop_auth_handoffs
              SET status = 'EXPIRED'
            WHERE completed_user_id = $1 AND status = 'COMPLETED'`,
          [targetUserId],
        );

        await client.query(
          `UPDATE public.trading_configurations
              SET auto_trade_enabled = FALSE
            WHERE user_id = $1 AND auto_trade_enabled = TRUE`,
          [targetUserId],
        );
        await client.query(
          `UPDATE public.agents
              SET status = 'OFFLINE'
            WHERE user_id = $1 AND status = 'ONLINE'`,
          [targetUserId],
        );
        await client.query(
          `UPDATE public.mt5_accounts
              SET connection_state = 'OFFLINE'
            WHERE user_id = $1 AND connection_state = 'ONLINE'`,
          [targetUserId],
        );

        const cancelledJobsRes = await client.query<{ id: string; prev_status: string }>(
          `WITH pre_exec AS (
             SELECT id, status AS prev_status
               FROM public.execution_jobs
              WHERE user_id = $1
                AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
              FOR UPDATE
           )
           UPDATE public.execution_jobs j
              SET status = 'CANCELLED',
                  safe_error_message = 'Customer account suspended by administrator'
             FROM pre_exec
            WHERE j.id = pre_exec.id
            RETURNING j.id, pre_exec.prev_status`,
          [targetUserId],
        );
        for (const cj of cancelledJobsRes.rows) {
          await client.query(
            `INSERT INTO public.execution_job_events (
               id, job_id, user_id, from_status, to_status, actor_type, reason
             )
             VALUES ($1, $2, $3, $4, 'CANCELLED', 'ADMIN', 'Customer account suspended by administrator')`,
            [uuidv7(), cj.id, targetUserId, cj.prev_status],
          );
        }

        await recompileEntitlementsAndLicenseInsideTx(
          client,
          targetUserId,
          'ADMIN_USER_SUSPENDED',
        );

        const auditRow = await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole,
          tenantUserId: targetUserId,
          action: 'ADMIN_USER_SUSPENDED',
          targetType: 'user',
          targetId: targetUserId,
          reason: body.justification,
          beforeState: { status: target.status },
          afterState: { status: 'SUSPENDED' },
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id,
             justification, ticket_reference
           )
           VALUES ($1, $2, $3, $4, $5, 'USER_GOVERNANCE', 'SUSPEND_USER', 'user', $6, $7, $8)`,
          [
            uuidv7(),
            auditRow.id,
            req.auth!.userId,
            actorRole,
            targetUserId,
            targetUserId,
            body.justification,
            body.ticketReference ?? null,
          ],
        );
      });

      res.status(200).json({ ok: true, data: { userId: targetUserId, status: 'SUSPENDED' } });
    }),
  );

  router.post(
    '/users/:id/reactivate',
    requirePermission(pool, 'admin:users:suspend'),
    asyncHandler(async (req, res) => {
      const targetUserId = uuidParamSchema.parse(req.params.id);
      const body = adminJustificationSchema.parse(req.body);
      const actorRole = resolveAdminActorRole(req.auth!.roles);

      await withPrivilegedContext(pool, actorRole, req.auth!.userId, async ({ client }) => {
        const targetRes = await client.query<{ status: string; email_verified_at: Date | null }>(
          `SELECT status, email_verified_at FROM public.users WHERE id = $1 FOR UPDATE`,
          [targetUserId],
        );
        const target = targetRes.rows[0];
        if (!target) {
          throw new AppError(404, 'USER_NOT_FOUND', 'Target user not found.');
        }

        const nextStatus = target.email_verified_at ? 'ACTIVE' : 'PENDING_VERIFICATION';
        await client.query(
          `UPDATE public.users
              SET status = $2, failed_login_count = 0, locked_until = NULL
            WHERE id = $1`,
          [targetUserId, nextStatus],
        );

        await recompileEntitlementsAndLicenseInsideTx(
          client,
          targetUserId,
          'ADMIN_USER_REACTIVATED',
        );

        const auditRow = await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole,
          tenantUserId: targetUserId,
          action: 'ADMIN_USER_REACTIVATED',
          targetType: 'user',
          targetId: targetUserId,
          reason: body.justification,
          beforeState: { status: target.status },
          afterState: { status: nextStatus },
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id,
             justification, ticket_reference
           )
           VALUES ($1, $2, $3, $4, $5, 'USER_GOVERNANCE', 'REACTIVATE_USER', 'user', $6, $7, $8)`,
          [
            uuidv7(),
            auditRow.id,
            req.auth!.userId,
            actorRole,
            targetUserId,
            targetUserId,
            body.justification,
            body.ticketReference ?? null,
          ],
        );
      });

      res.status(200).json({ ok: true, data: { userId: targetUserId, reactivated: true } });
    }),
  );

  router.post(
    '/users/:id/roles',
    requireRole(pool, 'SUPER_ADMIN'),
    requirePermission(pool, 'admin:roles:assign'),
    asyncHandler(async (req, res) => {
      const targetUserId = uuidParamSchema.parse(req.params.id);
      const body = assignRoleSchema.parse(req.body);

      await withPrivilegedContext(pool, 'SUPER_ADMIN', req.auth!.userId, async ({ client }) => {
        const userExists = await client.query(`SELECT 1 FROM public.users WHERE id = $1`, [
          targetUserId,
        ]);
        if (userExists.rowCount === 0) {
          throw new AppError(404, 'USER_NOT_FOUND', 'Target user not found.');
        }

        const roleRes = await client.query<{ id: string }>(
          `SELECT id FROM public.roles WHERE code = $1`,
          [body.roleCode],
        );
        const roleId = roleRes.rows[0]?.id;
        if (!roleId) {
          throw new AppError(404, 'ROLE_NOT_FOUND', 'Role not found.');
        }

        await client.query(
          `INSERT INTO public.user_roles (id, user_id, role_id, granted_by_user_id, granted_reason)
           VALUES ($1, $2, $3, $4, $5)
           ON CONFLICT (user_id, role_id) DO NOTHING`,
          [uuidv7(), targetUserId, roleId, req.auth!.userId, body.justification],
        );

        const auditRow = await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole: 'SUPER_ADMIN',
          tenantUserId: targetUserId,
          action: 'ADMIN_ROLE_GRANTED',
          targetType: 'user_role',
          targetId: `${targetUserId}:${body.roleCode}`,
          reason: body.justification,
          afterState: { roleCode: body.roleCode },
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id,
             justification, ticket_reference
           )
           VALUES ($1, $2, $3, 'SUPER_ADMIN', $4, 'RBAC_GOVERNANCE', 'GRANT_ROLE', 'user_role', $5, $6, $7)`,
          [
            uuidv7(),
            auditRow.id,
            req.auth!.userId,
            targetUserId,
            `${targetUserId}:${body.roleCode}`,
            body.justification,
            body.ticketReference ?? null,
          ],
        );
      });

      res.status(200).json({ ok: true, data: { userId: targetUserId, grantedRole: body.roleCode } });
    }),
  );

  router.delete(
    '/users/:id/roles/:roleCode',
    requireRole(pool, 'SUPER_ADMIN'),
    requirePermission(pool, 'admin:roles:assign'),
    asyncHandler(async (req, res) => {
      const targetUserId = uuidParamSchema.parse(req.params.id);
      const roleCode = roleParamSchema.parse(req.params.roleCode);
      const body = adminJustificationSchema.parse(req.body);

      if (roleCode === 'USER') {
        throw new AppError(400, 'BASE_ROLE_PROTECTED', 'Base USER role cannot be removed.');
      }

      await withPrivilegedContext(pool, 'SUPER_ADMIN', req.auth!.userId, async ({ client }) => {
        if (roleCode === 'SUPER_ADMIN') {
          // Lock all active SUPER_ADMIN user & user_roles rows FOR UPDATE to eliminate concurrent 2->0 revocation race (HIGH-T04-03)
          const activeSupers = await client.query<{ id: string }>(
            `SELECT u.id
               FROM public.user_roles ur
               JOIN public.roles r ON r.id = ur.role_id
               JOIN public.users u ON u.id = ur.user_id
              WHERE r.code = 'SUPER_ADMIN' AND u.status = 'ACTIVE'
              FOR UPDATE OF u, ur`,
          );
          const otherActiveSupers = activeSupers.rows.filter((r) => r.id !== targetUserId);
          if (otherActiveSupers.length === 0) {
            throw new AppError(
              409,
              'LAST_SUPER_ADMIN_PROTECTED',
              'Cannot remove SUPER_ADMIN role when no other active Super Administrator remains.',
            );
          }
        }

        const delRes = await client.query(
          `DELETE FROM public.user_roles ur
            USING public.roles r
            WHERE ur.role_id = r.id
              AND ur.user_id = $1
              AND r.code = $2`,
          [targetUserId, roleCode],
        );

        if (delRes.rowCount === 0) {
          throw new AppError(404, 'USER_ROLE_NOT_ASSIGNED', 'Target user does not hold this role.');
        }

        const auditRow = await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole: 'SUPER_ADMIN',
          tenantUserId: targetUserId,
          action: 'ADMIN_ROLE_REVOKED',
          targetType: 'user_role',
          targetId: `${targetUserId}:${roleCode}`,
          reason: body.justification,
          beforeState: { roleCode },
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id,
             justification, ticket_reference
           )
           VALUES ($1, $2, $3, 'SUPER_ADMIN', $4, 'RBAC_GOVERNANCE', 'REVOKE_ROLE', 'user_role', $5, $6, $7)`,
          [
            uuidv7(),
            auditRow.id,
            req.auth!.userId,
            targetUserId,
            `${targetUserId}:${roleCode}`,
            body.justification,
            body.ticketReference ?? null,
          ],
        );
      });

      res.status(200).json({ ok: true, data: { userId: targetUserId, revokedRole: roleCode } });
    }),
  );

  return router;
}
