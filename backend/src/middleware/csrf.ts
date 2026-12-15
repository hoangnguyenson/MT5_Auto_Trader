import type { CookieOptions, Request, Response } from 'express';
import { AppError } from '../common/errors.ts';
import { constantTimeEqualStr, generateOpaqueToken } from '../security/crypto.ts';

export const REFRESH_COOKIE_NAME = 'aurafx_rt';
export const CSRF_COOKIE_NAME = 'aurafx_csrf';

export function buildRefreshCookieOptions(maxAgeMs: number): CookieOptions {
  const isProd = process.env.NODE_ENV === 'production';
  return {
    httpOnly: true,
    secure: isProd,
    sameSite: 'strict',
    path: '/api/v1/auth',
    maxAge: maxAgeMs,
  };
}

export function buildCsrfCookieOptions(maxAgeMs: number): CookieOptions {
  const isProd = process.env.NODE_ENV === 'production';
  return {
    httpOnly: false,
    secure: isProd,
    sameSite: 'strict',
    path: '/',
    maxAge: maxAgeMs,
  };
}

export function issueAuthCookies(
  res: Response,
  rawRefreshToken: string,
  maxAgeMs = 30 * 24 * 60 * 60 * 1000,
): string {
  const csrfToken = generateOpaqueToken(24);
  res.cookie(REFRESH_COOKIE_NAME, rawRefreshToken, buildRefreshCookieOptions(maxAgeMs));
  res.cookie(CSRF_COOKIE_NAME, csrfToken, buildCsrfCookieOptions(maxAgeMs));
  return csrfToken;
}

export function clearAuthCookies(res: Response): void {
  const isProd = process.env.NODE_ENV === 'production';
  res.clearCookie(REFRESH_COOKIE_NAME, {
    httpOnly: true,
    secure: isProd,
    path: '/api/v1/auth',
    sameSite: 'strict',
  });
  res.clearCookie(CSRF_COOKIE_NAME, {
    httpOnly: false,
    secure: isProd,
    path: '/',
    sameSite: 'strict',
  });
}

function extractRefererOrigin(referer: string): string | null {
  try {
    return new URL(referer).origin;
  } catch {
    return null;
  }
}

/**
 * Verifies double-submit CSRF token and Origin/Referer allowlist whenever a state-changing
 * request relies on browser cookies (e.g., cookie-based refresh/logout).
 */
export function verifyCsrfForCookieMutation(req: Request, allowedOrigins: Set<string>): void {
  const origin = req.header('origin');
  const referer = req.header('referer');

  if (allowedOrigins.size > 0) {
    if (origin) {
      if (!allowedOrigins.has(origin)) {
        throw new AppError(403, 'CSRF_ORIGIN_DENIED', 'Cross-origin cookie mutation denied.');
      }
    } else if (referer) {
      const refOrigin = extractRefererOrigin(referer);
      if (!refOrigin || !allowedOrigins.has(refOrigin)) {
        throw new AppError(403, 'CSRF_ORIGIN_DENIED', 'Cross-origin referer cookie mutation denied.');
      }
    }
  }

  const cookieToken =
    typeof req.cookies?.[CSRF_COOKIE_NAME] === 'string'
      ? (req.cookies[CSRF_COOKIE_NAME] as string)
      : '';
  const headerToken = req.header('x-csrf-token') ?? '';

  if (!cookieToken || !headerToken || !constantTimeEqualStr(cookieToken, headerToken)) {
    throw new AppError(
      403,
      'CSRF_TOKEN_INVALID',
      'Missing or invalid CSRF token for cookie-authenticated request.',
    );
  }
}
