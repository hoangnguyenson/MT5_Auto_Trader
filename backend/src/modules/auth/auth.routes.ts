import { Router, type Request } from 'express';
import pg from 'pg';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import { requireAuth } from '../../middleware/auth_rbac.ts';
import {
  clearAuthCookies,
  issueAuthCookies,
  REFRESH_COOKIE_NAME,
  verifyCsrfForCookieMutation,
} from '../../middleware/csrf.ts';
import { verifyAccessJwt } from '../../security/crypto.ts';
import {
  changePasswordSchema,
  desktopHandoffCompleteSchema,
  desktopHandoffInitSchema,
  desktopHandoffPollSchema,
  disableTotpSchema,
  forgotPasswordSchema,
  googleCallbackSchema,
  loginSchema,
  mfaChallengeVerifySchema,
  refreshSchema,
  registerSchema,
  resendVerificationSchema,
  resetPasswordSchema,
  totpCodeSchema,
  verifyEmailSchema,
} from './auth.schemas.ts';
import { AuthService, type GoogleCodeExchangeVerifier, type RequestMeta } from './auth.service.ts';

function extractMeta(req: Request): RequestMeta {
  return {
    ipAddress: req.clientIp,
    userAgent: req.clientUserAgent,
    requestId: req.requestId,
  };
}

export function createAuthRouter(options: {
  pool: pg.Pool;
  allowedOrigins: Set<string>;
  googleVerifier?: GoogleCodeExchangeVerifier;
}): Router {
  const router = Router();
  const service = new AuthService(options.pool, options.googleVerifier);

  router.post(
    '/register',
    rateLimitMiddleware({ scope: 'auth:register:ip', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = registerSchema.parse(req.body);
      const data = await service.register(body, extractMeta(req));
      res.status(201).json({ ok: true, data });
    }),
  );

  router.post(
    '/verify-email',
    rateLimitMiddleware({ scope: 'auth:verify-email:ip', maxRequests: 20, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = verifyEmailSchema.parse(req.body);
      const data = await service.verifyEmail(body.token, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/resend-verification',
    rateLimitMiddleware({ scope: 'auth:resend-verif:ip', maxRequests: 5, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = resendVerificationSchema.parse(req.body);
      const data = await service.resendVerification(body.email, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/login',
    rateLimitMiddleware({ scope: 'auth:login:ip', maxRequests: 20, windowMs: 15 * 60_000 }),
    rateLimitMiddleware({
      scope: 'auth:login:email',
      maxRequests: 10,
      windowMs: 15 * 60_000,
      keyExtractor: (req) =>
        typeof req.body?.email === 'string'
          ? req.body.email.trim().toLowerCase()
          : (req.clientIp ?? 'unknown'),
    }),
    asyncHandler(async (req, res) => {
      const body = loginSchema.parse(req.body);
      const bundle = await service.login(body, extractMeta(req));
      const csrfToken = issueAuthCookies(res, bundle.refreshToken);
      const isDesktopClient = req.header('x-client-platform') === 'desktop-agent';

      res.status(200).json({
        ok: true,
        data: {
          accessToken: bundle.accessToken,
          accessTokenExpiresAt: bundle.accessTokenExpiresAt,
          csrfToken,
          sessionId: bundle.sessionId,
          user: bundle.user,
          suspiciousLoginDetected: bundle.suspiciousLoginDetected,
          ...(isDesktopClient ? { refreshToken: bundle.refreshToken } : {}),
        },
      });
    }),
  );

  router.post(
    '/refresh',
    rateLimitMiddleware({ scope: 'auth:refresh:ip', maxRequests: 30, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = refreshSchema.parse(req.body ?? {});
      const isDesktopClient = req.header('x-client-platform') === 'desktop-agent';
      let rawRefreshToken = '';

      if (isDesktopClient && body.refreshToken) {
        rawRefreshToken = body.refreshToken;
      } else {
        const cookieRt = req.cookies?.[REFRESH_COOKIE_NAME];
        if (typeof cookieRt !== 'string' || !cookieRt) {
          throw new AppError(401, 'REFRESH_TOKEN_MISSING', 'Refresh token cookie is required.');
        }
        verifyCsrfForCookieMutation(req, options.allowedOrigins);
        rawRefreshToken = cookieRt;
      }

      const bundle = await service.refreshSession(rawRefreshToken, extractMeta(req));
      const csrfToken = issueAuthCookies(res, bundle.refreshToken);

      res.status(200).json({
        ok: true,
        data: {
          accessToken: bundle.accessToken,
          accessTokenExpiresAt: bundle.accessTokenExpiresAt,
          csrfToken,
          sessionId: bundle.sessionId,
          user: bundle.user,
          ...(isDesktopClient ? { refreshToken: bundle.refreshToken } : {}),
        },
      });
    }),
  );

  router.post(
    '/logout',
    rateLimitMiddleware({ scope: 'auth:logout:ip', maxRequests: 30, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const authHeader = req.header('authorization');
      const cookieRt = req.cookies?.[REFRESH_COOKIE_NAME];
      const body = refreshSchema.parse(req.body ?? {});
      const isDesktopClient = req.header('x-client-platform') === 'desktop-agent';

      // 1. Desktop client passing explicit refreshToken in body
      if (isDesktopClient && body.refreshToken) {
        await service.logoutByRefreshToken(body.refreshToken, extractMeta(req));
      } else if (authHeader && authHeader.startsWith('Bearer ')) {
        // 2. Bearer JWT logout MUST cryptographically verify the Ed25519 JWT (never fall back to cookie without CSRF!)
        const rawJwt = authHeader.slice('Bearer '.length).trim();
        const claims = verifyAccessJwt(rawJwt);
        await service.logoutSessionId(claims.sub, claims.sid, extractMeta(req));
      } else if (typeof cookieRt === 'string' && cookieRt) {
        // 3. Browser cookie logout MUST unconditionally verify double-submit CSRF token & Origin/Referer!
        verifyCsrfForCookieMutation(req, options.allowedOrigins);
        await service.logoutByRefreshToken(cookieRt, extractMeta(req));
      }

      clearAuthCookies(res);
      res.status(200).json({ ok: true, data: { loggedOut: true } });
    }),
  );

  router.post(
    '/logout-all',
    requireAuth(options.pool),
    rateLimitMiddleware({ scope: 'auth:logout-all:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const revokedCount = await service.logoutAllSessions(req.auth!.userId, extractMeta(req));
      clearAuthCookies(res);
      res.status(200).json({ ok: true, data: { revokedCount } });
    }),
  );

  router.post(
    '/forgot-password',
    rateLimitMiddleware({ scope: 'auth:forgot-pw:ip', maxRequests: 5, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = forgotPasswordSchema.parse(req.body);
      const data = await service.forgotPassword(body.email, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/reset-password',
    rateLimitMiddleware({ scope: 'auth:reset-pw:ip', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = resetPasswordSchema.parse(req.body);
      const data = await service.resetPassword(body, extractMeta(req));
      clearAuthCookies(res);
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/change-password',
    requireAuth(options.pool),
    rateLimitMiddleware({ scope: 'auth:change-pw:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = changePasswordSchema.parse(req.body);
      const data = await service.changePassword(
        req.auth!.userId,
        req.auth!.sessionId,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/mfa/totp/setup',
    requireAuth(options.pool),
    rateLimitMiddleware({ scope: 'auth:totp-setup:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const data = await service.setupTotp(req.auth!.userId, req.auth!.email, extractMeta(req));
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/mfa/totp/enable',
    requireAuth(options.pool),
    rateLimitMiddleware({ scope: 'auth:totp-enable:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = totpCodeSchema.parse(req.body);
      const data = await service.enableTotp(
        req.auth!.userId,
        req.auth!.sessionId,
        req.auth!.roles,
        req.auth!.entitlementVersion,
        body.totpCode,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/mfa/totp/disable',
    requireAuth(options.pool),
    rateLimitMiddleware({ scope: 'auth:totp-disable:user', maxRequests: 10, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = disableTotpSchema.parse(req.body);
      const data = await service.disableTotp(
        req.auth!.userId,
        req.auth!.sessionId,
        req.auth!.roles,
        body,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/mfa/totp/challenge',
    rateLimitMiddleware({ scope: 'auth:totp-challenge:ip', maxRequests: 15, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = mfaChallengeVerifySchema.parse(req.body);
      const bundle = await service.verifyMfaChallenge(body, extractMeta(req));
      const csrfToken = issueAuthCookies(res, bundle.refreshToken);
      res.status(200).json({
        ok: true,
        data: {
          accessToken: bundle.accessToken,
          accessTokenExpiresAt: bundle.accessTokenExpiresAt,
          csrfToken,
          sessionId: bundle.sessionId,
          user: bundle.user,
          suspiciousLoginDetected: bundle.suspiciousLoginDetected,
        },
      });
    }),
  );

  router.get(
    '/google/start',
    rateLimitMiddleware({ scope: 'auth:google-start:ip', maxRequests: 30, windowMs: 15 * 60_000 }),
    (_req, res) => {
      const data = service.startGoogleOAuthPkce();
      res.status(200).json({ ok: true, data });
    },
  );

  router.post(
    '/google/callback',
    rateLimitMiddleware({ scope: 'auth:google-cb:ip', maxRequests: 15, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = googleCallbackSchema.parse(req.body);
      const bundle = await service.completeGoogleOAuthCallback(body, extractMeta(req));
      const csrfToken = issueAuthCookies(res, bundle.refreshToken);

      res.status(200).json({
        ok: true,
        data: {
          accessToken: bundle.accessToken,
          accessTokenExpiresAt: bundle.accessTokenExpiresAt,
          csrfToken,
          sessionId: bundle.sessionId,
          user: bundle.user,
          suspiciousLoginDetected: bundle.suspiciousLoginDetected,
        },
      });
    }),
  );

  router.post(
    '/desktop-handoff/init',
    rateLimitMiddleware({ scope: 'auth:handoff-init:ip', maxRequests: 15, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = desktopHandoffInitSchema.parse(req.body);
      const data = await service.initDesktopHandoff(body);
      res.status(201).json({ ok: true, data });
    }),
  );

  router.post(
    '/desktop-handoff/complete',
    requireAuth(options.pool),
    rateLimitMiddleware({ scope: 'auth:handoff-complete:user', maxRequests: 15, windowMs: 15 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = desktopHandoffCompleteSchema.parse(req.body);
      const data = await service.completeDesktopHandoff(
        req.auth!.userId,
        req.auth!.mfaVerified,
        req.auth!.roles,
        body.handoffCode,
        extractMeta(req),
      );
      res.status(200).json({ ok: true, data });
    }),
  );

  router.post(
    '/desktop-handoff/poll',
    rateLimitMiddleware({ scope: 'auth:handoff-poll:ip', maxRequests: 60, windowMs: 5 * 60_000 }),
    asyncHandler(async (req, res) => {
      const body = desktopHandoffPollSchema.parse(req.body);
      const result = await service.pollDesktopHandoff(body, extractMeta(req));
      res.status(200).json({ ok: true, data: result });
    }),
  );

  return router;
}
