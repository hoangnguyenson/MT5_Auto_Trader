import { Router } from 'express';
import pg from 'pg';
import { z } from 'zod';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withPrivilegedContext } from '../../db/client.ts';
import { requireAuth, requirePermission } from '../../middleware/auth_rbac.ts';
import { clearAuthCookies } from '../../middleware/csrf.ts';
import { verifyPasswordArgon2id } from '../../security/crypto.ts';

const updateProfileSchema = z
  .object({
    fullName: z.string().trim().min(2).max(160).optional(),
    countryCode: z
      .string()
      .trim()
      .toUpperCase()
      .regex(/^[A-Z]{2}$/)
      .optional(),
    preferredCurrency: z.enum(['VND', 'USD']).optional(),
    locale: z.string().trim().min(2).max(10).optional(),
    timezone: z.string().trim().min(2).max(64).optional(),
    telegramChatId: z.string().trim().max(64).nullable().optional(),
  })
  .refine((obj) => Object.keys(obj).length > 0, {
    message: 'At least one profile field must be provided.',
  });

const deactivateAccountSchema = z.object({
  currentPassword: z.string().min(1).max(128),
  reason: z.string().trim().max(255).optional(),
});

const uuidParamSchema = z.string().uuid();

export function createUsersRouter(pool: pg.Pool): Router {
  const router = Router();
  router.use(requireAuth(pool));

  router.get(
    '/me',
    requirePermission(pool, 'profile:read'),
    asyncHandler(async (req, res) => {
      const profile = await req.withTenantDb!(async ({ client }) => {
        const result = await client.query<{
          id: string;
          email: string;
          email_verified_at: Date | null;
          totp_enabled: boolean;
          status: string;
          entitlement_version: number;
          last_login_at: Date | null;
          created_at: Date;
          full_name: string;
          country_code: string;
          preferred_currency: string;
          locale: string;
          timezone: string;
          referral_code: string;
          affiliate_extension_seconds_available: string;
          affiliate_extension_seconds_pending: string;
          risk_disclosure_accepted_at: Date | null;
          risk_disclosure_version: string | null;
          telegram_chat_id: string | null;
        }>(
          `SELECT u.id, u.email, u.email_verified_at, u.totp_enabled, u.status,
                  u.entitlement_version, u.last_login_at, u.created_at,
                  p.full_name, p.country_code, p.preferred_currency, p.locale, p.timezone,
                  p.referral_code, p.affiliate_extension_seconds_available,
                  p.affiliate_extension_seconds_pending, p.risk_disclosure_accepted_at,
                  p.risk_disclosure_version, p.telegram_chat_id
             FROM public.users u
             JOIN public.user_profiles p ON p.user_id = u.id
            WHERE u.id = $1`,
          [req.auth!.userId],
        );
        return result.rows[0] ?? null;
      });

      if (!profile) {
        throw new AppError(404, 'USER_NOT_FOUND', 'User profile not found.');
      }

      res.status(200).json({
        ok: true,
        data: {
          id: profile.id,
          email: profile.email,
          emailVerifiedAt: profile.email_verified_at,
          totpEnabled: profile.totp_enabled,
          mfaVerified: req.auth!.mfaVerified,
          status: profile.status,
          roles: req.auth!.roles,
          entitlementVersion: profile.entitlement_version,
          lastLoginAt: profile.last_login_at,
          createdAt: profile.created_at,
          profile: {
            fullName: profile.full_name,
            countryCode: profile.country_code,
            preferredCurrency: profile.preferred_currency,
            locale: profile.locale,
            timezone: profile.timezone,
            referralCode: profile.referral_code,
            affiliateExtensionSecondsAvailable: Number(
              profile.affiliate_extension_seconds_available,
            ),
            affiliateExtensionSecondsPending: Number(profile.affiliate_extension_seconds_pending),
            riskDisclosureAcceptedAt: profile.risk_disclosure_accepted_at,
            riskDisclosureVersion: profile.risk_disclosure_version,
            telegramChatId: profile.telegram_chat_id,
          },
        },
      });
    }),
  );

  router.patch(
    '/me',
    requirePermission(pool, 'profile:write'),
    asyncHandler(async (req, res) => {
      const body = updateProfileSchema.parse(req.body);

      const updated = await req.withTenantDb!(async ({ client }) => {
        const resUpdate = await client.query<{
          full_name: string;
          country_code: string;
          preferred_currency: string;
          locale: string;
          timezone: string;
          telegram_chat_id: string | null;
        }>(
          `UPDATE public.user_profiles
              SET full_name = COALESCE($2, full_name),
                  country_code = COALESCE($3, country_code),
                  preferred_currency = COALESCE($4, preferred_currency),
                  locale = COALESCE($5, locale),
                  timezone = COALESCE($6, timezone),
                  telegram_chat_id = CASE WHEN $7::boolean THEN $8 ELSE telegram_chat_id END
            WHERE user_id = $1
            RETURNING full_name, country_code, preferred_currency, locale, timezone, telegram_chat_id`,
          [
            req.auth!.userId,
            body.fullName ?? null,
            body.countryCode ?? null,
            body.preferredCurrency ?? null,
            body.locale ?? null,
            body.timezone ?? null,
            body.telegramChatId !== undefined,
            body.telegramChatId ?? null,
          ],
        );

        await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole: req.auth!.roles[0] ?? 'USER',
          tenantUserId: req.auth!.userId,
          action: 'USER_PROFILE_UPDATED',
          targetType: 'user_profile',
          targetId: req.auth!.userId,
          afterState: resUpdate.rows[0] as unknown as Record<string, unknown>,
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });

        return resUpdate.rows[0]!;
      });

      res.status(200).json({
        ok: true,
        data: {
          fullName: updated.full_name,
          countryCode: updated.country_code,
          preferredCurrency: updated.preferred_currency,
          locale: updated.locale,
          timezone: updated.timezone,
          telegramChatId: updated.telegram_chat_id,
        },
      });
    }),
  );

  router.get(
    '/me/sessions',
    requirePermission(pool, 'profile:read'),
    asyncHandler(async (req, res) => {
      const sessions = await req.withTenantDb!(async ({ client }) => {
        const rows = await client.query<{
          id: string;
          mfa_verified: boolean;
          ip_address: string;
          user_agent: string;
          expires_at: Date;
          last_used_at: Date;
          revoked_at: Date | null;
          revoke_reason: string | null;
          created_at: Date;
        }>(
          `SELECT id, mfa_verified, ip_address, user_agent, expires_at,
                  last_used_at, revoked_at, revoke_reason, created_at
             FROM public.user_sessions
            WHERE user_id = $1
            ORDER BY last_used_at DESC
            LIMIT 50`,
          [req.auth!.userId],
        );
        return rows.rows.map((s) => ({
          id: s.id,
          isCurrent: s.id === req.auth!.sessionId,
          mfaVerified: s.mfa_verified,
          ipAddress: s.ip_address,
          userAgent: s.user_agent,
          expiresAt: s.expires_at,
          lastUsedAt: s.last_used_at,
          revokedAt: s.revoked_at,
          revokeReason: s.revoke_reason,
          createdAt: s.created_at,
        }));
      });

      res.status(200).json({ ok: true, data: { sessions } });
    }),
  );

  router.delete(
    '/me/sessions/:id',
    requirePermission(pool, 'profile:write'),
    asyncHandler(async (req, res) => {
      const targetSessionId = uuidParamSchema.parse(req.params.id);

      await req.withTenantDb!(async ({ client }) => {
        const rev = await client.query(
          `UPDATE public.user_sessions
              SET revoked_at = COALESCE(revoked_at, NOW()),
                  revoke_reason = COALESCE(revoke_reason, 'USER_SESSION_REVOKED')
            WHERE id = $1 AND user_id = $2`,
          [targetSessionId, req.auth!.userId],
        );

        if (rev.rowCount === 0) {
          throw new AppError(404, 'SESSION_NOT_FOUND', 'Session not found.');
        }

        await appendAuditLog(client, {
          actorUserId: req.auth!.userId,
          actorRole: req.auth!.roles[0] ?? 'USER',
          tenantUserId: req.auth!.userId,
          action: 'USER_SESSION_REVOKED',
          targetType: 'user_session',
          targetId: targetSessionId,
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });
      });

      if (targetSessionId === req.auth!.sessionId) {
        clearAuthCookies(res);
      }

      res.status(200).json({ ok: true, data: { revokedSessionId: targetSessionId } });
    }),
  );

  router.post(
    '/me/deactivate',
    requirePermission(pool, 'profile:write'),
    rateLimitMiddleware({ scope: 'users:deactivate:user', maxRequests: 5, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = deactivateAccountSchema.parse(req.body);
      const userId = req.auth!.userId;

      const isSuperAdmin = req.auth!.roles.includes('SUPER_ADMIN');
      const runDeactivation = async (client: pg.PoolClient) => {
        if (isSuperAdmin) {
          const activeSupers = await client.query<{ id: string }>(
            `SELECT u.id
               FROM public.user_roles ur
               JOIN public.roles r ON r.id = ur.role_id
               JOIN public.users u ON u.id = ur.user_id
              WHERE r.code = 'SUPER_ADMIN' AND u.status = 'ACTIVE'
              FOR UPDATE OF u`,
          );
          const otherActiveSupers = activeSupers.rows.filter((r) => r.id !== userId);
          if (otherActiveSupers.length === 0) {
            throw new AppError(
              409,
              'LAST_SUPER_ADMIN_PROTECTED',
              'Cannot deactivate the last active Super Administrator account.',
            );
          }
        }

        const userRes = await client.query<{ password_hash: string | null }>(
          `SELECT password_hash FROM public.users WHERE id = $1 FOR UPDATE`,
          [userId],
        );
        const pwHash = userRes.rows[0]?.password_hash;
        if (!pwHash || !(await verifyPasswordArgon2id(pwHash, body.currentPassword))) {
          throw new AppError(401, 'INVALID_CURRENT_PASSWORD', 'Current password is incorrect.');
        }

        await client.query(`UPDATE public.users SET status = 'DEACTIVATED' WHERE id = $1`, [
          userId,
        ]);
        await client.query(
          `UPDATE public.user_sessions
              SET revoked_at = NOW(), revoke_reason = 'ACCOUNT_DEACTIVATED'
            WHERE user_id = $1 AND revoked_at IS NULL`,
          [userId],
        );
        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(), revoke_reason = 'ACCOUNT_DEACTIVATED'
            WHERE user_id = $1 AND revoked_at IS NULL`,
          [userId],
        );

        await appendAuditLog(client, {
          actorUserId: userId,
          actorRole: req.auth!.roles[0] ?? 'USER',
          tenantUserId: userId,
          action: 'USER_ACCOUNT_DEACTIVATED',
          targetType: 'user',
          targetId: userId,
          reason: body.reason ?? 'Customer self-deactivation',
          ipAddress: req.clientIp,
          userAgent: req.clientUserAgent,
          requestId: req.requestId,
        });
      };

      // Execute SUPER_ADMIN last-admin guard + deactivation inside ONE atomic transaction (LOW-T05-01)
      if (isSuperAdmin) {
        await withPrivilegedContext(pool, 'SUPER_ADMIN', userId, async ({ client }) => {
          await runDeactivation(client);
          await client.query(
            `UPDATE public.desktop_auth_handoffs
                SET status = 'EXPIRED'
              WHERE completed_user_id = $1 AND status = 'COMPLETED'`,
            [userId],
          );
        });
      } else {
        await req.withTenantDb!(async ({ client }) => {
          await runDeactivation(client);
        });
        await withPrivilegedContext(pool, 'SYSTEM', userId, async ({ client }) => {
          await client.query(
            `UPDATE public.desktop_auth_handoffs
                SET status = 'EXPIRED'
              WHERE completed_user_id = $1 AND status = 'COMPLETED'`,
            [userId],
          );
        });
      }

      clearAuthCookies(res);
      res.status(200).json({ ok: true, data: { status: 'DEACTIVATED' } });
    }),
  );

  return router;
}
