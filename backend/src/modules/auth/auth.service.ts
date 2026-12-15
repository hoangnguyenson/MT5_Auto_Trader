import crypto from 'node:crypto';
import pg from 'pg';
import type { z } from 'zod';
import { AppError } from '../../common/errors.ts';
import { enqueueNotification } from '../../common/mail_outbox.ts';
import { globalRateLimiter } from '../../common/rate_limit.ts';
import { appendAuditLog } from '../../db/audit.ts';
import {
  withLookupBootstrapContext,
  withPrivilegedContext,
  withTenantContext,
} from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import {
  buildOtpAuthUri,
  decryptTotpSecret,
  encryptTotpSecret,
  generateOpaqueToken,
  generateTotpSecretBase32,
  hashPasswordArgon2id,
  sha256Hex,
  signAccessJwt,
  verifyDummyPasswordArgon2id,
  verifyPasswordArgon2id,
  verifyTotpCode,
} from '../../security/crypto.ts';
import type {
  changePasswordSchema,
  desktopHandoffInitSchema,
  desktopHandoffPollSchema,
  disableTotpSchema,
  googleCallbackSchema,
  loginSchema,
  mfaChallengeVerifySchema,
  registerSchema,
  resetPasswordSchema,
} from './auth.schemas.ts';

const MAX_FAILED_LOGIN_ATTEMPTS = 5;
const LOCKOUT_DURATION_MINUTES = 15;
const REFRESH_SESSION_TTL_MS = 30 * 24 * 60 * 60 * 1000;
const EMAIL_VERIFY_TTL_MS = 24 * 60 * 60 * 1000;
const PASSWORD_RESET_TTL_MS = 30 * 60 * 1000;
const GOOGLE_PKCE_TTL_MS = 10 * 60 * 1000;
const MFA_CHALLENGE_TTL_MS = 5 * 60 * 1000;
const DESKTOP_HANDOFF_TTL_MS = 5 * 60 * 1000;
const MAX_EPHEMERAL_STATE_ENTRIES = 2_000;

export interface RequestMeta {
  ipAddress: string;
  userAgent: string;
  requestId: string;
}

export interface IssuedSessionBundle {
  accessToken: string;
  accessTokenExpiresAt: string;
  refreshToken: string;
  sessionId: string;
  user: {
    id: string;
    email: string;
    fullName: string;
    roles: string[];
    mfaVerified: boolean;
    totpEnabled: boolean;
    preferredCurrency: string;
    referralCode: string;
    entitlementVersion: number;
  };
  suspiciousLoginDetected: boolean;
}

export interface GoogleVerifiedIdentity {
  email: string;
  emailVerified: boolean;
  fullName: string;
  googleSub: string;
}

export type GoogleCodeExchangeVerifier = (params: {
  code: string;
  codeVerifier: string;
  redirectUri: string;
}) => Promise<GoogleVerifiedIdentity>;

interface PkceStateEntry {
  codeVerifier: string;
  expiresAtMs: number;
}

interface MfaChallengeEntry {
  userId: string;
  expiresAtMs: number;
}

function generateReferralCode(): string {
  const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const bytes = crypto.randomBytes(8);
  let code = 'AFX';
  for (const b of bytes) {
    code += alphabet[b % alphabet.length];
  }
  return code;
}

function pruneBoundedMap<V extends { expiresAtMs: number }>(
  map: Map<string, V>,
  maxEntries = MAX_EPHEMERAL_STATE_ENTRIES,
  nowMs = Date.now(),
): void {
  for (const [k, v] of map.entries()) {
    if (v.expiresAtMs <= nowMs) {
      map.delete(k);
    }
  }
  while (map.size >= maxEntries) {
    const oldest = map.keys().next().value;
    if (!oldest) break;
    map.delete(oldest);
  }
}

async function insertUserProfileWithUniqueReferralCode(
  client: pg.PoolClient,
  params: {
    userId: string;
    fullName: string;
    countryCode: string;
    preferredCurrency: string;
  },
): Promise<void> {
  let inserted = false;
  for (let attempt = 0; attempt < 5 && !inserted; attempt += 1) {
    const referralCode = generateReferralCode();
    await client.query('SAVEPOINT sp_ref_code');
    try {
      await client.query(
        `INSERT INTO public.user_profiles (
           user_id, full_name, country_code, preferred_currency, referral_code,
           risk_disclosure_accepted_at, risk_disclosure_version
         )
         VALUES ($1, $2, $3, $4, $5, NOW(), 'v1.0')`,
        [
          params.userId,
          params.fullName,
          params.countryCode,
          params.preferredCurrency,
          referralCode,
        ],
      );
      await client.query('RELEASE SAVEPOINT sp_ref_code');
      inserted = true;
    } catch (err: unknown) {
      await client.query('ROLLBACK TO SAVEPOINT sp_ref_code');
      if ((err as { code?: string }).code !== '23505') {
        throw err;
      }
    }
  }
  if (!inserted) {
    throw new AppError(500, 'REFERRAL_CODE_COLLISION', 'Could not allocate unique referral code.');
  }
}

async function recordFailedAuthAttemptInsideTx(
  client: pg.PoolClient,
  userId: string,
  currentFailedCount: number,
  failureAction: string,
  meta: RequestMeta,
): Promise<{ shouldLock: boolean; lockedUntil: Date | null }> {
  const nextCount = currentFailedCount + 1;
  const shouldLock = nextCount >= MAX_FAILED_LOGIN_ATTEMPTS;
  const lockedUntil = shouldLock
    ? new Date(Date.now() + LOCKOUT_DURATION_MINUTES * 60_000)
    : null;

  await client.query(
    `UPDATE public.users
        SET failed_login_count = $2,
            locked_until = COALESCE($3, locked_until)
      WHERE id = $1`,
    [userId, nextCount, lockedUntil],
  );

  await appendAuditLog(client, {
    actorUserId: userId,
    actorRole: 'USER',
    tenantUserId: userId,
    action: shouldLock ? 'AUTH_ACCOUNT_LOCKED' : failureAction,
    targetType: 'user',
    targetId: userId,
    afterState: { failedLoginCount: nextCount, locked: shouldLock },
    ipAddress: meta.ipAddress,
    userAgent: meta.userAgent,
    requestId: meta.requestId,
  });

  return { shouldLock, lockedUntil };
}

async function defaultGoogleCodeExchangeVerifier(params: {
  code: string;
  codeVerifier: string;
  redirectUri: string;
}): Promise<GoogleVerifiedIdentity> {
  const clientId = process.env.GOOGLE_CLIENT_ID;
  const clientSecret = process.env.GOOGLE_CLIENT_SECRET;
  if (!clientId || !clientSecret) {
    throw new AppError(
      503,
      'GOOGLE_OAUTH_NOT_CONFIGURED',
      'Google OAuth is not configured on this server environment.',
    );
  }

  const tokenResp = await fetch('https://oauth2.googleapis.com/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      client_id: clientId,
      client_secret: clientSecret,
      code: params.code,
      code_verifier: params.codeVerifier,
      grant_type: 'authorization_code',
      redirect_uri: params.redirectUri,
    }),
  });

  if (!tokenResp.ok) {
    throw new AppError(401, 'GOOGLE_OAUTH_EXCHANGE_FAILED', 'Failed to exchange Google OAuth code.');
  }

  const tokenData = (await tokenResp.json()) as { access_token?: string };
  if (!tokenData.access_token) {
    throw new AppError(401, 'GOOGLE_OAUTH_EXCHANGE_FAILED', 'Missing Google OAuth access token.');
  }

  const userResp = await fetch('https://openidconnect.googleapis.com/v1/userinfo', {
    headers: { Authorization: `Bearer ${tokenData.access_token}` },
  });
  if (!userResp.ok) {
    throw new AppError(401, 'GOOGLE_USERINFO_FAILED', 'Failed to fetch Google user profile.');
  }

  const profile = (await userResp.json()) as {
    sub?: string;
    email?: string;
    email_verified?: boolean;
    name?: string;
  };
  if (!profile.sub || !profile.email) {
    throw new AppError(401, 'GOOGLE_PROFILE_INCOMPLETE', 'Incomplete Google user profile.');
  }

  return {
    googleSub: profile.sub,
    email: profile.email.trim().toLowerCase(),
    emailVerified: Boolean(profile.email_verified),
    fullName: (profile.name ?? profile.email.split('@')[0] ?? 'Trader').slice(0, 160),
  };
}

export class AuthService {
  private readonly pool: pg.Pool;
  private readonly googleVerifier: GoogleCodeExchangeVerifier;
  private readonly pkceStates = new Map<string, PkceStateEntry>();
  private readonly mfaChallenges = new Map<string, MfaChallengeEntry>();

  constructor(pool: pg.Pool, googleVerifier?: GoogleCodeExchangeVerifier) {
    this.pool = pool;
    this.googleVerifier = googleVerifier ?? defaultGoogleCodeExchangeVerifier;
  }

  public async register(
    input: z.infer<typeof registerSchema>,
    meta: RequestMeta,
  ): Promise<{ userId: string; email: string; status: string; verificationRequired: boolean }> {
    const precheck = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const existing = await client.query<{ user_id: string }>(
        `SELECT * FROM public.fn_resolve_user_for_login($1)`,
        [input.email],
      );
      let referrerId: string | null = null;
      if (input.referralCode) {
        const refRes = await client.query<{ fn_resolve_referrer_by_code: string | null }>(
          `SELECT public.fn_resolve_referrer_by_code($1)`,
          [input.referralCode],
        );
        referrerId = refRes.rows[0]?.fn_resolve_referrer_by_code ?? null;
      }
      return { alreadyExists: (existing.rowCount ?? 0) > 0, referrerId };
    });

    if (precheck.alreadyExists) {
      throw new AppError(
        409,
        'EMAIL_ALREADY_REGISTERED',
        'An account with this email address already exists.',
      );
    }

    const passwordHash = await hashPasswordArgon2id(input.password);
    const newUserId = uuidv7();
    const rawVerifyToken = generateOpaqueToken(32);
    const verifyTokenHash = sha256Hex(rawVerifyToken);
    const verifyExpiresAt = new Date(Date.now() + EMAIL_VERIFY_TTL_MS);

    await withTenantContext(this.pool, newUserId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.users (
           id, email, password_hash, status, referred_by_user_id
         )
         VALUES ($1, $2, $3, 'PENDING_VERIFICATION', $4)`,
        [newUserId, input.email, passwordHash, precheck.referrerId],
      );

      await insertUserProfileWithUniqueReferralCode(client, {
        userId: newUserId,
        fullName: input.fullName,
        countryCode: input.countryCode,
        preferredCurrency: input.preferredCurrency,
      });

      await client.query(
        `INSERT INTO public.auth_verification_tokens (
           id, user_id, token_type, token_hash, expires_at
         )
         VALUES ($1, $2, 'EMAIL_VERIFICATION', $3, $4)`,
        [uuidv7(), newUserId, verifyTokenHash, verifyExpiresAt],
      );

      await enqueueNotification(client, {
        userId: newUserId,
        channel: 'EMAIL',
        templateCode: 'EMAIL_VERIFICATION',
        idempotencyKey: `email-verify:${verifyTokenHash.slice(0, 24)}`,
        recipient: input.email,
        safePayload: { expiresAt: verifyExpiresAt.toISOString() },
        ephemeralTestVariables: { token: rawVerifyToken },
      });

      await appendAuditLog(client, {
        actorUserId: newUserId,
        actorRole: 'USER',
        tenantUserId: newUserId,
        action: 'AUTH_USER_REGISTERED',
        targetType: 'user',
        targetId: newUserId,
        afterState: {
          email: input.email,
          countryCode: input.countryCode,
          preferredCurrency: input.preferredCurrency,
          referredByUserId: precheck.referrerId,
          riskDisclosureVersion: 'v1.0',
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    await withPrivilegedContext(this.pool, 'SYSTEM', newUserId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
         SELECT $1, $2, r.id, 'Default customer role on registration'
           FROM public.roles r
          WHERE r.code = 'USER'
         ON CONFLICT (user_id, role_id) DO NOTHING`,
        [uuidv7(), newUserId],
      );
    });

    return {
      userId: newUserId,
      email: input.email,
      status: 'PENDING_VERIFICATION',
      verificationRequired: true,
    };
  }

  public async verifyEmail(rawToken: string, meta: RequestMeta): Promise<{ verified: true; userId: string }> {
    const tokenHash = sha256Hex(rawToken.trim());
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ user_id: string; token_id: string }>(
        `SELECT * FROM public.fn_resolve_user_by_verification_token('EMAIL_VERIFICATION', $1)`,
        [tokenHash],
      );
      return res.rows[0] ?? null;
    });

    if (!resolved) {
      throw new AppError(400, 'INVALID_OR_EXPIRED_TOKEN', 'Email verification token is invalid or expired.');
    }

    await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      const tokUpdate = await client.query(
        `UPDATE public.auth_verification_tokens
            SET consumed_at = NOW()
          WHERE id = $1 AND user_id = $2 AND consumed_at IS NULL AND expires_at > NOW()`,
        [resolved.token_id, resolved.user_id],
      );
      if (tokUpdate.rowCount === 0) {
        throw new AppError(400, 'INVALID_OR_EXPIRED_TOKEN', 'Verification token was already consumed.');
      }

      await client.query(
        `UPDATE public.users
            SET email_verified_at = COALESCE(email_verified_at, NOW()),
                status = CASE WHEN status = 'PENDING_VERIFICATION' THEN 'ACTIVE' ELSE status END
          WHERE id = $1`,
        [resolved.user_id],
      );

      await appendAuditLog(client, {
        actorUserId: resolved.user_id,
        actorRole: 'USER',
        tenantUserId: resolved.user_id,
        action: 'AUTH_EMAIL_VERIFIED',
        targetType: 'user',
        targetId: resolved.user_id,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    return { verified: true, userId: resolved.user_id };
  }

  public async resendVerification(email: string, meta: RequestMeta): Promise<{ accepted: true }> {
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ user_id: string; status: string }>(
        `SELECT * FROM public.fn_resolve_user_for_login($1)`,
        [email],
      );
      return res.rows[0] ?? null;
    });

    if (!resolved || resolved.status !== 'PENDING_VERIFICATION') {
      return { accepted: true };
    }

    const rawVerifyToken = generateOpaqueToken(32);
    const verifyTokenHash = sha256Hex(rawVerifyToken);
    const verifyExpiresAt = new Date(Date.now() + EMAIL_VERIFY_TTL_MS);

    await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      await client.query(
        `INSERT INTO public.auth_verification_tokens (
           id, user_id, token_type, token_hash, expires_at
         )
         VALUES ($1, $2, 'EMAIL_VERIFICATION', $3, $4)`,
        [uuidv7(), resolved.user_id, verifyTokenHash, verifyExpiresAt],
      );

      await enqueueNotification(client, {
        userId: resolved.user_id,
        channel: 'EMAIL',
        templateCode: 'EMAIL_VERIFICATION',
        idempotencyKey: `email-verify:${verifyTokenHash.slice(0, 24)}`,
        recipient: email,
        safePayload: { expiresAt: verifyExpiresAt.toISOString() },
        ephemeralTestVariables: { token: rawVerifyToken },
      });

      await appendAuditLog(client, {
        actorUserId: resolved.user_id,
        actorRole: 'USER',
        tenantUserId: resolved.user_id,
        action: 'AUTH_VERIFICATION_RESENT',
        targetType: 'user',
        targetId: resolved.user_id,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    return { accepted: true };
  }

  public async login(
    input: z.infer<typeof loginSchema>,
    meta: RequestMeta,
  ): Promise<IssuedSessionBundle> {
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ user_id: string; status: string }>(
        `SELECT * FROM public.fn_resolve_user_for_login($1)`,
        [input.email],
      );
      return res.rows[0] ?? null;
    });

    if (!resolved) {
      await verifyDummyPasswordArgon2id(input.password);
      throw new AppError(401, 'INVALID_CREDENTIALS', 'Invalid email or password.');
    }

    const txResult = await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      const userRes = await client.query<{
        id: string;
        email: string;
        password_hash: string | null;
        totp_secret_enc: Buffer | null;
        totp_enabled: boolean;
        status: string;
        entitlement_version: number;
        failed_login_count: number;
        locked_until: Date | null;
      }>(
        `SELECT id, email, password_hash, totp_secret_enc, totp_enabled,
                status, entitlement_version, failed_login_count, locked_until
           FROM public.users
          WHERE id = $1
          FOR UPDATE`,
        [resolved.user_id],
      );

      const user = userRes.rows[0];
      if (!user) {
        return { kind: 'INVALID_CREDENTIALS' as const };
      }

      if (user.locked_until && user.locked_until.getTime() > Date.now()) {
        await appendAuditLog(client, {
          actorUserId: user.id,
          actorRole: 'USER',
          tenantUserId: user.id,
          action: 'AUTH_LOGIN_BLOCKED_LOCKED',
          targetType: 'user',
          targetId: user.id,
          ipAddress: meta.ipAddress,
          userAgent: meta.userAgent,
          requestId: meta.requestId,
        });
        return { kind: 'LOCKED' as const, lockedUntil: user.locked_until };
      }

      const passwordOk = user.password_hash
        ? await verifyPasswordArgon2id(user.password_hash, input.password)
        : (await verifyDummyPasswordArgon2id(input.password), false);

      if (!passwordOk) {
        const fail = await recordFailedAuthAttemptInsideTx(
          client,
          user.id,
          user.failed_login_count,
          'AUTH_LOGIN_FAILED',
          meta,
        );
        return fail.shouldLock
          ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
          : { kind: 'INVALID_CREDENTIALS' as const };
      }

      if (user.status === 'PENDING_VERIFICATION') {
        return { kind: 'EMAIL_NOT_VERIFIED' as const };
      }
      if (user.status === 'SUSPENDED') {
        return { kind: 'SUSPENDED' as const };
      }
      if (user.status !== 'ACTIVE') {
        return { kind: 'INACTIVE' as const };
      }

      let mfaVerified = false;
      if (user.totp_enabled) {
        if (!input.totpCode) {
          return { kind: 'MFA_REQUIRED' as const };
        }
        if (!user.totp_secret_enc) {
          throw new AppError(500, 'TOTP_CONFIG_ERROR', 'MFA enabled without secret.');
        }
        const secretBase32 = decryptTotpSecret(user.totp_secret_enc, user.id);
        const totpOk = verifyTotpCode(secretBase32, input.totpCode);
        const notReplayed =
          totpOk &&
          globalRateLimiter.consumeNonceOnce(`totp:${user.id}:${input.totpCode}`, 60_000);
        if (!notReplayed) {
          // Increment failed_login_count & lock account on repeated TOTP brute-force attempts (HIGH-T04-02)
          const fail = await recordFailedAuthAttemptInsideTx(
            client,
            user.id,
            user.failed_login_count,
            'AUTH_MFA_VERIFICATION_FAILED',
            meta,
          );
          return fail.shouldLock
            ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
            : { kind: 'INVALID_MFA' as const };
        }
        mfaVerified = true;
      }

      const bundle = await this.issueSessionInsideTenantTx(client, user.id, mfaVerified, meta);
      return { kind: 'SUCCESS' as const, bundle };
    });

    switch (txResult.kind) {
      case 'SUCCESS':
        return txResult.bundle;
      case 'LOCKED':
        throw new AppError(
          423,
          'ACCOUNT_LOCKED',
          'Account is temporarily locked due to repeated failed authentication attempts.',
          { lockedUntil: txResult.lockedUntil.toISOString() },
        );
      case 'EMAIL_NOT_VERIFIED':
        throw new AppError(
          403,
          'EMAIL_NOT_VERIFIED',
          'Please verify your email address before signing in.',
        );
      case 'SUSPENDED':
        throw new AppError(403, 'ACCOUNT_SUSPENDED', 'Your account has been suspended.');
      case 'INACTIVE':
        throw new AppError(403, 'ACCOUNT_DEACTIVATED', 'This account has been deactivated.');
      case 'MFA_REQUIRED':
        throw new AppError(
          401,
          'MFA_TOTP_REQUIRED',
          'Two-factor authentication code is required.',
        );
      case 'INVALID_MFA':
        throw new AppError(401, 'INVALID_MFA_CODE', 'Invalid or replayed two-factor code.');
      case 'INVALID_CREDENTIALS':
      default:
        throw new AppError(401, 'INVALID_CREDENTIALS', 'Invalid email or password.');
    }
  }

  public async refreshSession(rawRefreshToken: string, meta: RequestMeta): Promise<IssuedSessionBundle> {
    const refreshHash = sha256Hex(rawRefreshToken.trim());
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{
        user_id: string;
        session_id: string;
        token_family_id: string;
      }>(`SELECT * FROM public.fn_resolve_user_by_session_refresh_hash($1)`, [refreshHash]);
      return res.rows[0] ?? null;
    });

    if (!resolved) {
      throw new AppError(401, 'INVALID_REFRESH_TOKEN', 'Refresh token is invalid.');
    }

    const txResult = await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      const sessRes = await client.query<{
        id: string;
        token_family_id: string;
        mfa_verified: boolean;
        expires_at: Date;
        revoked_at: Date | null;
      }>(
        `SELECT id, token_family_id, mfa_verified, expires_at, revoked_at
           FROM public.user_sessions
          WHERE id = $1 AND user_id = $2
          FOR UPDATE`,
        [resolved.session_id, resolved.user_id],
      );

      const session = sessRes.rows[0];
      if (!session) {
        return { kind: 'INVALID' as const };
      }

      if (session.revoked_at !== null) {
        await client.query(
          `UPDATE public.user_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'REFRESH_TOKEN_REUSE_DETECTED'
            WHERE user_id = $1 AND token_family_id = $2 AND revoked_at IS NULL`,
          [resolved.user_id, session.token_family_id],
        );

        await appendAuditLog(client, {
          actorUserId: resolved.user_id,
          actorRole: 'USER',
          tenantUserId: resolved.user_id,
          action: 'AUTH_REFRESH_TOKEN_REUSE_DETECTED',
          targetType: 'session_family',
          targetId: session.token_family_id,
          ipAddress: meta.ipAddress,
          userAgent: meta.userAgent,
          requestId: meta.requestId,
        });

        return { kind: 'REUSE_DETECTED' as const };
      }

      if (session.expires_at.getTime() <= Date.now()) {
        await client.query(
          `UPDATE public.user_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'EXPIRED'
            WHERE id = $1`,
          [session.id],
        );
        return { kind: 'EXPIRED' as const };
      }

      const userRes = await client.query<{ status: string }>(
        `SELECT status FROM public.users WHERE id = $1`,
        [resolved.user_id],
      );
      if (userRes.rows[0]?.status !== 'ACTIVE') {
        return { kind: 'INACTIVE_USER' as const };
      }

      await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'ROTATED',
                last_used_at = NOW()
          WHERE id = $1`,
        [session.id],
      );

      const bundle = await this.issueSessionInsideTenantTx(
        client,
        resolved.user_id,
        session.mfa_verified,
        meta,
        session.token_family_id,
        false,
      );
      return { kind: 'SUCCESS' as const, bundle };
    });

    if (txResult.kind === 'SUCCESS') {
      return txResult.bundle;
    }
    if (txResult.kind === 'REUSE_DETECTED') {
      throw new AppError(
        401,
        'REFRESH_TOKEN_REUSE_DETECTED',
        'Refresh token reuse detected. Session family has been revoked for your security.',
      );
    }
    throw new AppError(401, 'REFRESH_TOKEN_EXPIRED', 'Session has expired or is no longer valid.');
  }

  public async logoutByRefreshToken(rawRefreshToken: string, meta: RequestMeta): Promise<void> {
    const refreshHash = sha256Hex(rawRefreshToken.trim());
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{
        user_id: string;
        session_id: string;
        token_family_id: string;
      }>(`SELECT * FROM public.fn_resolve_user_by_session_refresh_hash($1)`, [refreshHash]);
      return res.rows[0] ?? null;
    });
    if (!resolved) return;

    await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = COALESCE(revoked_at, NOW()),
                revoke_reason = COALESCE(revoke_reason, 'USER_LOGOUT')
          WHERE user_id = $1 AND token_family_id = $2`,
        [resolved.user_id, resolved.token_family_id],
      );
      await appendAuditLog(client, {
        actorUserId: resolved.user_id,
        actorRole: 'USER',
        tenantUserId: resolved.user_id,
        action: 'AUTH_LOGOUT',
        targetType: 'user_session',
        targetId: resolved.session_id,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });
  }

  public async logoutSessionId(userId: string, sessionId: string, meta: RequestMeta): Promise<void> {
    await withTenantContext(this.pool, userId, async ({ client }) => {
      await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = COALESCE(revoked_at, NOW()),
                revoke_reason = COALESCE(revoke_reason, 'USER_LOGOUT')
          WHERE id = $1 AND user_id = $2`,
        [sessionId, userId],
      );
      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'AUTH_LOGOUT',
        targetType: 'user_session',
        targetId: sessionId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });
  }

  private async expirePendingDesktopHandoffsForUser(userId: string): Promise<void> {
    await withPrivilegedContext(this.pool, 'SYSTEM', userId, async ({ client }) => {
      await client.query(
        `UPDATE public.desktop_auth_handoffs
            SET status = 'EXPIRED'
          WHERE completed_user_id = $1 AND status = 'COMPLETED'`,
        [userId],
      );
    });
  }

  public async logoutAllSessions(userId: string, meta: RequestMeta): Promise<number> {
    const count = await withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'USER_LOGOUT_ALL'
          WHERE user_id = $1 AND revoked_at IS NULL`,
        [userId],
      );
      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'AUTH_LOGOUT_ALL_SESSIONS',
        targetType: 'user',
        targetId: userId,
        afterState: { revokedCount: res.rowCount ?? 0 },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
      return res.rowCount ?? 0;
    });
    await this.expirePendingDesktopHandoffsForUser(userId);
    return count;
  }

  public async forgotPassword(email: string, meta: RequestMeta): Promise<{ accepted: true }> {
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ user_id: string; status: string }>(
        `SELECT * FROM public.fn_resolve_user_for_login($1)`,
        [email],
      );
      return res.rows[0] ?? null;
    });

    if (!resolved || resolved.status === 'DEACTIVATED') {
      return { accepted: true };
    }

    const rawResetToken = generateOpaqueToken(32);
    const resetHash = sha256Hex(rawResetToken);
    const expiresAt = new Date(Date.now() + PASSWORD_RESET_TTL_MS);

    await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      await client.query(
        `INSERT INTO public.auth_verification_tokens (
           id, user_id, token_type, token_hash, expires_at
         )
         VALUES ($1, $2, 'PASSWORD_RESET', $3, $4)`,
        [uuidv7(), resolved.user_id, resetHash, expiresAt],
      );

      await enqueueNotification(client, {
        userId: resolved.user_id,
        channel: 'EMAIL',
        templateCode: 'PASSWORD_RESET',
        idempotencyKey: `pw-reset:${resetHash.slice(0, 24)}`,
        recipient: email,
        safePayload: { expiresAt: expiresAt.toISOString() },
        ephemeralTestVariables: { token: rawResetToken },
      });

      await appendAuditLog(client, {
        actorUserId: resolved.user_id,
        actorRole: 'USER',
        tenantUserId: resolved.user_id,
        action: 'AUTH_PASSWORD_RESET_REQUESTED',
        targetType: 'user',
        targetId: resolved.user_id,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    return { accepted: true };
  }

  public async resetPassword(
    input: z.infer<typeof resetPasswordSchema>,
    meta: RequestMeta,
  ): Promise<{ reset: true }> {
    const tokenHash = sha256Hex(input.token.trim());
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ user_id: string; token_id: string }>(
        `SELECT * FROM public.fn_resolve_user_by_verification_token('PASSWORD_RESET', $1)`,
        [tokenHash],
      );
      return res.rows[0] ?? null;
    });

    if (!resolved) {
      throw new AppError(400, 'INVALID_OR_EXPIRED_TOKEN', 'Password reset token is invalid or expired.');
    }

    const newHash = await hashPasswordArgon2id(input.newPassword);

    await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      const consumed = await client.query(
        `UPDATE public.auth_verification_tokens
            SET consumed_at = NOW()
          WHERE id = $1 AND user_id = $2 AND consumed_at IS NULL AND expires_at > NOW()`,
        [resolved.token_id, resolved.user_id],
      );
      if (consumed.rowCount === 0) {
        throw new AppError(400, 'INVALID_OR_EXPIRED_TOKEN', 'Password reset token already consumed.');
      }

      await client.query(
        `UPDATE public.users
            SET password_hash = $2,
                failed_login_count = 0,
                locked_until = NULL
          WHERE id = $1`,
        [resolved.user_id, newHash],
      );

      // Revoke ALL active web sessions AND device sessions upon password reset (MED-T04-01)
      await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'PASSWORD_RESET'
          WHERE user_id = $1 AND revoked_at IS NULL`,
        [resolved.user_id],
      );
      await client.query(
        `UPDATE public.device_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'PASSWORD_RESET'
          WHERE user_id = $1 AND revoked_at IS NULL`,
        [resolved.user_id],
      );

      await appendAuditLog(client, {
        actorUserId: resolved.user_id,
        actorRole: 'USER',
        tenantUserId: resolved.user_id,
        action: 'AUTH_PASSWORD_RESET_COMPLETED',
        targetType: 'user',
        targetId: resolved.user_id,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    await this.expirePendingDesktopHandoffsForUser(resolved.user_id);
    return { reset: true };
  }

  public async changePassword(
    userId: string,
    currentSessionId: string,
    input: z.infer<typeof changePasswordSchema>,
    meta: RequestMeta,
  ): Promise<{ changed: true }> {
    const newHash = await hashPasswordArgon2id(input.newPassword);

    const outcome = await withTenantContext(this.pool, userId, async ({ client }) => {
      const userRes = await client.query<{
        password_hash: string | null;
        failed_login_count: number;
        locked_until: Date | null;
      }>(
        `SELECT password_hash, failed_login_count, locked_until FROM public.users WHERE id = $1 FOR UPDATE`,
        [userId],
      );
      const user = userRes.rows[0];
      if (user?.locked_until && user.locked_until.getTime() > Date.now()) {
        return { kind: 'LOCKED' as const, lockedUntil: user.locked_until };
      }
      if (!user?.password_hash || !(await verifyPasswordArgon2id(user.password_hash, input.currentPassword))) {
        const fail = await recordFailedAuthAttemptInsideTx(
          client,
          userId,
          user?.failed_login_count ?? 0,
          'AUTH_CHANGE_PASSWORD_FAILED',
          meta,
        );
        return fail.shouldLock
          ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
          : { kind: 'INVALID_CURRENT_PASSWORD' as const };
      }

      await client.query(
        `UPDATE public.users SET password_hash = $2, failed_login_count = 0 WHERE id = $1`,
        [userId, newHash],
      );

      await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'PASSWORD_CHANGED'
          WHERE user_id = $1 AND id <> $2 AND revoked_at IS NULL`,
        [userId, currentSessionId],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'AUTH_PASSWORD_CHANGED',
        targetType: 'user',
        targetId: userId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { kind: 'SUCCESS' as const };
    });

    if (outcome.kind === 'LOCKED') {
      throw new AppError(423, 'ACCOUNT_LOCKED', 'Account temporarily locked.', {
        lockedUntil: outcome.lockedUntil.toISOString(),
      });
    }
    if (outcome.kind === 'INVALID_CURRENT_PASSWORD') {
      throw new AppError(401, 'INVALID_CURRENT_PASSWORD', 'Current password is incorrect.');
    }

    await this.expirePendingDesktopHandoffsForUser(userId);
    return { changed: true };
  }

  public async setupTotp(
    userId: string,
    email: string,
    meta: RequestMeta,
  ): Promise<{ secretBase32: string; otpauthUri: string }> {
    const secretBase32 = generateTotpSecretBase32();
    const encrypted = encryptTotpSecret(secretBase32, userId);
    const otpauthUri = buildOtpAuthUri(email, secretBase32);

    await withTenantContext(this.pool, userId, async ({ client }) => {
      const current = await client.query<{ totp_enabled: boolean }>(
        `SELECT totp_enabled FROM public.users WHERE id = $1 FOR UPDATE`,
        [userId],
      );
      if (current.rows[0]?.totp_enabled) {
        throw new AppError(409, 'TOTP_ALREADY_ENABLED', 'Two-factor authentication is already enabled.');
      }

      await client.query(
        `UPDATE public.users SET totp_secret_enc = $2, totp_enabled = FALSE WHERE id = $1`,
        [userId, encrypted],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'AUTH_TOTP_SETUP_INITIATED',
        targetType: 'user',
        targetId: userId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    return { secretBase32, otpauthUri };
  }

  public async enableTotp(
    userId: string,
    sessionId: string,
    roles: string[],
    entitlementVersion: number,
    totpCode: string,
    meta: RequestMeta,
  ): Promise<{ enabled: true; accessToken: string; accessTokenExpiresAt: string }> {
    const outcome = await withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{
        totp_secret_enc: Buffer | null;
        totp_enabled: boolean;
        failed_login_count: number;
        locked_until: Date | null;
      }>(
        `SELECT totp_secret_enc, totp_enabled, failed_login_count, locked_until
           FROM public.users
          WHERE id = $1
          FOR UPDATE`,
        [userId],
      );
      const user = res.rows[0];
      if (!user?.totp_secret_enc) {
        return { kind: 'NOT_SETUP' as const };
      }
      if (user.locked_until && user.locked_until.getTime() > Date.now()) {
        return { kind: 'LOCKED' as const, lockedUntil: user.locked_until };
      }

      const secretBase32 = decryptTotpSecret(user.totp_secret_enc, userId);
      const ok =
        verifyTotpCode(secretBase32, totpCode) &&
        globalRateLimiter.consumeNonceOnce(`totp:${userId}:${totpCode}`, 60_000);
      if (!ok) {
        const fail = await recordFailedAuthAttemptInsideTx(
          client,
          userId,
          user.failed_login_count,
          'AUTH_TOTP_ENABLE_FAILED',
          meta,
        );
        return fail.shouldLock
          ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
          : { kind: 'INVALID_MFA' as const };
      }

      await client.query(
        `UPDATE public.users SET totp_enabled = TRUE, failed_login_count = 0 WHERE id = $1`,
        [userId],
      );
      await client.query(
        `UPDATE public.user_sessions SET mfa_verified = TRUE WHERE id = $1 AND user_id = $2`,
        [sessionId, userId],
      );
      // Revoke other active un-MFA'd web sessions upon enabling 2FA (MED-T04-01)
      await client.query(
        `UPDATE public.user_sessions
            SET revoked_at = NOW(), revoke_reason = 'TOTP_MFA_ENABLED'
          WHERE user_id = $1 AND id <> $2 AND revoked_at IS NULL AND mfa_verified = FALSE`,
        [userId, sessionId],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: roles[0] ?? 'USER',
        tenantUserId: userId,
        action: 'AUTH_TOTP_ENABLED',
        targetType: 'user',
        targetId: userId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { kind: 'SUCCESS' as const };
    });

    if (outcome.kind === 'NOT_SETUP') {
      throw new AppError(400, 'TOTP_NOT_SETUP', 'Call /mfa/totp/setup before enabling TOTP.');
    }
    if (outcome.kind === 'LOCKED') {
      throw new AppError(423, 'ACCOUNT_LOCKED', 'Account temporarily locked.', {
        lockedUntil: outcome.lockedUntil.toISOString(),
      });
    }
    if (outcome.kind === 'INVALID_MFA') {
      throw new AppError(401, 'INVALID_MFA_CODE', 'Invalid or replayed TOTP verification code.');
    }

    await this.expirePendingDesktopHandoffsForUser(userId);

    const signed = signAccessJwt({
      userId,
      sessionId,
      roles,
      mfaVerified: true,
      entitlementVersion,
    });

    return {
      enabled: true,
      accessToken: signed.token,
      accessTokenExpiresAt: signed.expiresAt.toISOString(),
    };
  }

  public async disableTotp(
    userId: string,
    sessionId: string,
    roles: string[],
    input: z.infer<typeof disableTotpSchema>,
    meta: RequestMeta,
  ): Promise<{ disabled: true }> {
    // Administrators and Super Administrators are never permitted to disable 2FA (HIGH-T05-01)
    if (roles.includes('ADMIN') || roles.includes('SUPER_ADMIN')) {
      throw new AppError(
        403,
        'ADMIN_MFA_MANDATORY',
        'Administrators and Super Administrators are not permitted to disable two-factor authentication.',
      );
    }

    const outcome = await withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{
        password_hash: string | null;
        totp_secret_enc: Buffer | null;
        totp_enabled: boolean;
        failed_login_count: number;
        locked_until: Date | null;
      }>(
        `SELECT password_hash, totp_secret_enc, totp_enabled, failed_login_count, locked_until
           FROM public.users
          WHERE id = $1
          FOR UPDATE`,
        [userId],
      );
      const user = res.rows[0];
      if (!user?.totp_enabled || !user.totp_secret_enc) {
        return { kind: 'NOT_ENABLED' as const };
      }
      if (user.locked_until && user.locked_until.getTime() > Date.now()) {
        return { kind: 'LOCKED' as const, lockedUntil: user.locked_until };
      }
      if (!user.password_hash || !(await verifyPasswordArgon2id(user.password_hash, input.currentPassword))) {
        const fail = await recordFailedAuthAttemptInsideTx(
          client,
          userId,
          user.failed_login_count,
          'AUTH_TOTP_DISABLE_FAILED',
          meta,
        );
        return fail.shouldLock
          ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
          : { kind: 'INVALID_CURRENT_PASSWORD' as const };
      }

      const secretBase32 = decryptTotpSecret(user.totp_secret_enc, userId);
      const ok =
        verifyTotpCode(secretBase32, input.totpCode) &&
        globalRateLimiter.consumeNonceOnce(`totp:${userId}:${input.totpCode}`, 60_000);
      if (!ok) {
        const fail = await recordFailedAuthAttemptInsideTx(
          client,
          userId,
          user.failed_login_count,
          'AUTH_TOTP_DISABLE_FAILED',
          meta,
        );
        return fail.shouldLock
          ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
          : { kind: 'INVALID_MFA' as const };
      }

      await client.query(
        `UPDATE public.users SET totp_enabled = FALSE, totp_secret_enc = NULL, failed_login_count = 0 WHERE id = $1`,
        [userId],
      );
      await client.query(
        `UPDATE public.user_sessions SET mfa_verified = FALSE WHERE id = $1 AND user_id = $2`,
        [sessionId, userId],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'AUTH_TOTP_DISABLED',
        targetType: 'user',
        targetId: userId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { kind: 'SUCCESS' as const };
    });

    if (outcome.kind === 'NOT_ENABLED') {
      throw new AppError(400, 'TOTP_NOT_ENABLED', 'Two-factor authentication is not enabled.');
    }
    if (outcome.kind === 'LOCKED') {
      throw new AppError(423, 'ACCOUNT_LOCKED', 'Account temporarily locked.', {
        lockedUntil: outcome.lockedUntil.toISOString(),
      });
    }
    if (outcome.kind === 'INVALID_CURRENT_PASSWORD') {
      throw new AppError(401, 'INVALID_CURRENT_PASSWORD', 'Current password is incorrect.');
    }
    if (outcome.kind === 'INVALID_MFA') {
      throw new AppError(401, 'INVALID_MFA_CODE', 'Invalid or replayed TOTP verification code.');
    }

    return { disabled: true };
  }

  public startGoogleOAuthPkce(): { authorizationUrl: string; state: string } {
    pruneBoundedMap(this.pkceStates);

    const clientId = process.env.GOOGLE_CLIENT_ID;
    if (!clientId && process.env.NODE_ENV === 'production') {
      throw new AppError(
        503,
        'GOOGLE_OAUTH_NOT_CONFIGURED',
        'Google OAuth is not configured on this server environment.',
      );
    }

    const effectiveClientId = clientId || 'google-oauth-client-unconfigured';
    const redirectUri =
      process.env.GOOGLE_REDIRECT_URI || 'http://localhost:5173/auth/google-callback';

    const state = generateOpaqueToken(24);
    const codeVerifier = generateOpaqueToken(32);
    const codeChallenge = crypto
      .createHash('sha256')
      .update(codeVerifier, 'utf8')
      .digest('base64url');

    this.pkceStates.set(sha256Hex(state), {
      codeVerifier,
      expiresAtMs: Date.now() + GOOGLE_PKCE_TTL_MS,
    });

    const params = new URLSearchParams({
      client_id: effectiveClientId,
      redirect_uri: redirectUri,
      response_type: 'code',
      scope: 'openid email profile',
      state,
      code_challenge: codeChallenge,
      code_challenge_method: 'S256',
      prompt: 'select_account',
    });

    return {
      authorizationUrl: `https://accounts.google.com/o/oauth2/v2/auth?${params.toString()}`,
      state,
    };
  }

  public async completeGoogleOAuthCallback(
    input: z.infer<typeof googleCallbackSchema>,
    meta: RequestMeta,
  ): Promise<IssuedSessionBundle> {
    const stateHash = sha256Hex(input.state);
    const pkce = this.pkceStates.get(stateHash);
    this.pkceStates.delete(stateHash);

    if (!pkce || pkce.expiresAtMs <= Date.now()) {
      throw new AppError(400, 'INVALID_OAUTH_STATE', 'Google OAuth PKCE state is invalid or expired.');
    }

    const redirectUri =
      process.env.GOOGLE_REDIRECT_URI || 'http://localhost:5173/auth/google-callback';
    const googleUser = await this.googleVerifier({
      code: input.code,
      codeVerifier: pkce.codeVerifier,
      redirectUri,
    });

    if (!googleUser.emailVerified) {
      throw new AppError(
        403,
        'GOOGLE_EMAIL_UNVERIFIED',
        'Google account email address is not verified.',
      );
    }

    const existing = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ user_id: string; status: string }>(
        `SELECT * FROM public.fn_resolve_user_for_login($1)`,
        [googleUser.email],
      );
      return res.rows[0] ?? null;
    });

    if (!existing) {
      if (!input.acceptRiskDisclosure) {
        throw new AppError(
          400,
          'RISK_DISCLOSURE_REQUIRED',
          'Risk disclosure acceptance is required to create an account.',
        );
      }
      const targetUserId = uuidv7();
      await withTenantContext(this.pool, targetUserId, async ({ client }) => {
        await client.query(
          `INSERT INTO public.users (id, email, email_verified_at, status)
           VALUES ($1, $2, NOW(), 'ACTIVE')`,
          [targetUserId, googleUser.email],
        );
        await insertUserProfileWithUniqueReferralCode(client, {
          userId: targetUserId,
          fullName: googleUser.fullName,
          countryCode: 'VN',
          preferredCurrency: 'VND',
        });
        await appendAuditLog(client, {
          actorUserId: targetUserId,
          actorRole: 'USER',
          tenantUserId: targetUserId,
          action: 'AUTH_GOOGLE_OAUTH_REGISTERED',
          targetType: 'user',
          targetId: targetUserId,
          afterState: { email: googleUser.email },
          ipAddress: meta.ipAddress,
          userAgent: meta.userAgent,
          requestId: meta.requestId,
        });
      });

      await withPrivilegedContext(this.pool, 'SYSTEM', targetUserId, async ({ client }) => {
        await client.query(
          `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
           SELECT $1, $2, r.id, 'Default USER role on Google OAuth registration'
             FROM public.roles r
            WHERE r.code = 'USER'
           ON CONFLICT (user_id, role_id) DO NOTHING`,
          [uuidv7(), targetUserId],
        );
      });

      return withTenantContext(this.pool, targetUserId, ({ client }) =>
        this.issueSessionInsideTenantTx(client, targetUserId, false, meta),
      );
    }

    if (existing.status === 'SUSPENDED') {
      throw new AppError(403, 'ACCOUNT_SUSPENDED', 'Your account has been suspended.');
    }
    if (existing.status === 'DEACTIVATED') {
      throw new AppError(403, 'ACCOUNT_DEACTIVATED', 'Your account has been deactivated.');
    }

    const targetUserId = existing.user_id;

    // Strictly enforce TOTP 2FA & lockout on existing accounts signing in via Google OAuth (HIGH-T04-01)
    const txResult = await withTenantContext(this.pool, targetUserId, async ({ client }) => {
      const userRes = await client.query<{
        totp_enabled: boolean;
        totp_secret_enc: Buffer | null;
        failed_login_count: number;
        locked_until: Date | null;
      }>(
        `SELECT totp_enabled, totp_secret_enc, failed_login_count, locked_until
           FROM public.users
          WHERE id = $1
          FOR UPDATE`,
        [targetUserId],
      );
      const user = userRes.rows[0]!;
      if (user.locked_until && user.locked_until.getTime() > Date.now()) {
        return { kind: 'LOCKED' as const, lockedUntil: user.locked_until };
      }

      await client.query(
        `UPDATE public.users
            SET email_verified_at = COALESCE(email_verified_at, NOW()),
                status = CASE WHEN status = 'PENDING_VERIFICATION' THEN 'ACTIVE' ELSE status END
          WHERE id = $1`,
        [targetUserId],
      );

      let mfaVerified = false;
      if (user.totp_enabled) {
        if (!input.totpCode) {
          return { kind: 'MFA_CHALLENGE_REQUIRED' as const };
        }
        if (!user.totp_secret_enc) {
          throw new AppError(500, 'TOTP_CONFIG_ERROR', 'MFA enabled without secret.');
        }
        const secretBase32 = decryptTotpSecret(user.totp_secret_enc, targetUserId);
        const totpOk =
          verifyTotpCode(secretBase32, input.totpCode) &&
          globalRateLimiter.consumeNonceOnce(`totp:${targetUserId}:${input.totpCode}`, 60_000);
        if (!totpOk) {
          const fail = await recordFailedAuthAttemptInsideTx(
            client,
            targetUserId,
            user.failed_login_count,
            'AUTH_OAUTH_MFA_FAILED',
            meta,
          );
          return fail.shouldLock
            ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
            : { kind: 'INVALID_MFA' as const };
        }
        mfaVerified = true;
      }

      const bundle = await this.issueSessionInsideTenantTx(client, targetUserId, mfaVerified, meta);
      return { kind: 'SUCCESS' as const, bundle };
    });

    if (txResult.kind === 'SUCCESS') {
      return txResult.bundle;
    }
    if (txResult.kind === 'LOCKED') {
      throw new AppError(423, 'ACCOUNT_LOCKED', 'Account temporarily locked.', {
        lockedUntil: txResult.lockedUntil.toISOString(),
      });
    }
    if (txResult.kind === 'INVALID_MFA') {
      throw new AppError(401, 'INVALID_MFA_CODE', 'Invalid or replayed two-factor code.');
    }

    // Issue bounded single-use 5m MFA challenge token so OAuth 2-step TOTP completes cleanly without bypassing 2FA
    pruneBoundedMap(this.mfaChallenges);
    const mfaChallengeToken = generateOpaqueToken(32);
    this.mfaChallenges.set(sha256Hex(mfaChallengeToken), {
      userId: targetUserId,
      expiresAtMs: Date.now() + MFA_CHALLENGE_TTL_MS,
    });
    throw new AppError(
      401,
      'MFA_TOTP_REQUIRED',
      'Two-factor authentication code is required to complete sign-in.',
      { mfaChallengeToken },
    );
  }

  public async verifyMfaChallenge(
    input: z.infer<typeof mfaChallengeVerifySchema>,
    meta: RequestMeta,
  ): Promise<IssuedSessionBundle> {
    const challengeHash = sha256Hex(input.mfaChallengeToken);
    const entry = this.mfaChallenges.get(challengeHash);
    if (!entry || entry.expiresAtMs <= Date.now()) {
      this.mfaChallenges.delete(challengeHash);
      throw new AppError(401, 'INVALID_MFA_CHALLENGE', 'MFA challenge token is invalid or expired.');
    }

    const txResult = await withTenantContext(this.pool, entry.userId, async ({ client }) => {
      const userRes = await client.query<{
        status: string;
        totp_enabled: boolean;
        totp_secret_enc: Buffer | null;
        failed_login_count: number;
        locked_until: Date | null;
      }>(
        `SELECT status, totp_enabled, totp_secret_enc, failed_login_count, locked_until
           FROM public.users
          WHERE id = $1
          FOR UPDATE`,
        [entry.userId],
      );
      const user = userRes.rows[0];
      if (!user || user.status !== 'ACTIVE' || !user.totp_enabled || !user.totp_secret_enc) {
        return { kind: 'INVALID_ACCOUNT' as const };
      }
      if (user.locked_until && user.locked_until.getTime() > Date.now()) {
        return { kind: 'LOCKED' as const, lockedUntil: user.locked_until };
      }

      const secretBase32 = decryptTotpSecret(user.totp_secret_enc, entry.userId);
      const ok =
        verifyTotpCode(secretBase32, input.totpCode) &&
        globalRateLimiter.consumeNonceOnce(`totp:${entry.userId}:${input.totpCode}`, 60_000);
      if (!ok) {
        const fail = await recordFailedAuthAttemptInsideTx(
          client,
          entry.userId,
          user.failed_login_count,
          'AUTH_OAUTH_MFA_CHALLENGE_FAILED',
          meta,
        );
        return fail.shouldLock
          ? { kind: 'LOCKED' as const, lockedUntil: fail.lockedUntil! }
          : { kind: 'INVALID_MFA' as const };
      }

      const bundle = await this.issueSessionInsideTenantTx(client, entry.userId, true, meta);
      return { kind: 'SUCCESS' as const, bundle };
    });

    if (txResult.kind === 'SUCCESS') {
      this.mfaChallenges.delete(challengeHash);
      return txResult.bundle;
    }
    if (txResult.kind === 'LOCKED') {
      this.mfaChallenges.delete(challengeHash);
      throw new AppError(423, 'ACCOUNT_LOCKED', 'Account temporarily locked.', {
        lockedUntil: txResult.lockedUntil.toISOString(),
      });
    }
    if (txResult.kind === 'INVALID_MFA') {
      throw new AppError(401, 'INVALID_MFA_CODE', 'Invalid or replayed two-factor code.');
    }
    this.mfaChallenges.delete(challengeHash);
    throw new AppError(401, 'INVALID_MFA_CHALLENGE', 'Account is ineligible for MFA completion.');
  }

  public async initDesktopHandoff(
    input: z.infer<typeof desktopHandoffInitSchema>,
  ): Promise<{ handoffId: string; expiresAt: string }> {
    const handoffId = uuidv7();
    const codeHash = sha256Hex(input.handoffCode);
    const expiresAt = new Date(Date.now() + DESKTOP_HANDOFF_TTL_MS);

    await withLookupBootstrapContext(this.pool, async ({ client }) => {
      await client.query(`SELECT public.fn_create_desktop_handoff($1, $2, $3, $4, $5, $6)`, [
        handoffId,
        codeHash,
        input.hwidSignalHash,
        input.provider,
        input.requireEmailKey,
        expiresAt,
      ]);
    });

    return { handoffId, expiresAt: expiresAt.toISOString() };
  }

  public async completeDesktopHandoff(
    userId: string,
    sessionMfaVerified: boolean,
    roles: string[],
    handoffCode: string,
    meta: RequestMeta,
  ): Promise<{ completed: true }> {
    const codeHash = sha256Hex(handoffCode);
    await withTenantContext(this.pool, userId, async ({ client }) => {
      const userRes = await client.query<{ totp_enabled: boolean }>(
        `SELECT totp_enabled FROM public.users WHERE id = $1`,
        [userId],
      );
      const totpEnabled = Boolean(userRes.rows[0]?.totp_enabled);
      const requiresMfa =
        totpEnabled || roles.includes('ADMIN') || roles.includes('SUPER_ADMIN');
      if (requiresMfa && !sessionMfaVerified) {
        throw new AppError(
          403,
          'MFA_TOTP_REQUIRED',
          'An MFA-verified session is required to authorize desktop login handoff.',
        );
      }

      const res = await client.query<{ fn_complete_desktop_handoff: boolean }>(
        `SELECT public.fn_complete_desktop_handoff($1, $2)`,
        [codeHash, userId],
      );
      if (!res.rows[0]?.fn_complete_desktop_handoff) {
        throw new AppError(
          404,
          'HANDOFF_NOT_FOUND_OR_EXPIRED',
          'Desktop login handoff request is invalid, expired, or already completed.',
        );
      }

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: roles[0] ?? 'USER',
        tenantUserId: userId,
        action: 'AUTH_DESKTOP_HANDOFF_COMPLETED',
        targetType: 'desktop_handoff',
        targetId: codeHash.slice(0, 16),
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    });

    return { completed: true };
  }

  public async pollDesktopHandoff(
    input: z.infer<typeof desktopHandoffPollSchema>,
    meta: RequestMeta,
  ): Promise<
    | { status: 'PENDING' | 'EXPIRED' | 'CONSUMED'; session: null }
    | { status: 'AUTHENTICATED'; session: IssuedSessionBundle }
  > {
    const codeHash = sha256Hex(input.handoffCode);
    const consumed = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{
        handoff_id: string;
        status: 'PENDING' | 'EXPIRED' | 'CONSUMED';
        completed_user_id: string | null;
      }>(`SELECT * FROM public.fn_consume_desktop_handoff($1, $2)`, [
        codeHash,
        input.hwidSignalHash,
      ]);
      return res.rows[0] ?? null;
    });

    if (!consumed) {
      throw new AppError(404, 'HANDOFF_NOT_FOUND', 'Desktop handoff not found.');
    }

    if (consumed.status === 'CONSUMED' && consumed.completed_user_id) {
      const session = await withTenantContext(
        this.pool,
        consumed.completed_user_id,
        async ({ client }) => {
          const userCheck = await client.query<{ status: string; totp_enabled: boolean }>(
            `SELECT status, totp_enabled FROM public.users WHERE id = $1`,
            [consumed.completed_user_id],
          );
          if (userCheck.rows[0]?.status !== 'ACTIVE') {
            throw new AppError(403, 'ACCOUNT_NOT_ACTIVE', 'Completed handoff account is not active.');
          }
          // completeDesktopHandoff strictly enforced sessionMfaVerified === true when totp_enabled === true
          return this.issueSessionInsideTenantTx(
            client,
            consumed.completed_user_id!,
            Boolean(userCheck.rows[0]?.totp_enabled),
            meta,
          );
        },
      );
      return { status: 'AUTHENTICATED', session };
    }

    return { status: consumed.status, session: null };
  }

  private async issueSessionInsideTenantTx(
    client: pg.PoolClient,
    userId: string,
    mfaVerified: boolean,
    meta: RequestMeta,
    existingFamilyId?: string,
    runSuspiciousLoginCheck = true,
  ): Promise<IssuedSessionBundle> {
    const userRes = await client.query<{
      id: string;
      email: string;
      totp_enabled: boolean;
      entitlement_version: number;
      full_name: string;
      preferred_currency: string;
      referral_code: string;
    }>(
      `SELECT u.id, u.email, u.totp_enabled, u.entitlement_version,
              p.full_name, p.preferred_currency, p.referral_code
         FROM public.users u
         JOIN public.user_profiles p ON p.user_id = u.id
        WHERE u.id = $1`,
      [userId],
    );

    const userRow = userRes.rows[0];
    if (!userRow) {
      throw new AppError(404, 'USER_NOT_FOUND', 'User profile not found.');
    }

    const rolesRes = await client.query<{ code: string }>(
      `SELECT r.code
         FROM public.user_roles ur
         JOIN public.roles r ON r.id = ur.role_id
        WHERE ur.user_id = $1
        ORDER BY r.code ASC`,
      [userId],
    );
    const roles = rolesRes.rows.length > 0 ? rolesRes.rows.map((r) => r.code) : ['USER'];

    let suspiciousLoginDetected = false;
    if (runSuspiciousLoginCheck) {
      const priorSessions = await client.query<{ ip_address: string; user_agent: string }>(
        `SELECT ip_address, user_agent
           FROM public.user_sessions
          WHERE user_id = $1
          LIMIT 25`,
        [userId],
      );
      if (priorSessions.rows.length > 0) {
        const seenIp = priorSessions.rows.some((s) => s.ip_address === meta.ipAddress);
        const seenUa = priorSessions.rows.some((s) => s.user_agent === meta.userAgent);
        if (!seenIp && !seenUa) {
          suspiciousLoginDetected = true;
        }
      }
    }

    const sessionId = uuidv7();
    const tokenFamilyId = existingFamilyId ?? uuidv7();
    const rawRefreshToken = generateOpaqueToken(32);
    const refreshTokenHash = sha256Hex(rawRefreshToken);
    const sessionExpiresAt = new Date(Date.now() + REFRESH_SESSION_TTL_MS);

    await client.query(
      `INSERT INTO public.user_sessions (
         id, user_id, token_family_id, refresh_token_hash, mfa_verified,
         ip_address, user_agent, expires_at, last_used_at
       )
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())`,
      [
        sessionId,
        userId,
        tokenFamilyId,
        refreshTokenHash,
        mfaVerified,
        meta.ipAddress,
        meta.userAgent,
        sessionExpiresAt,
      ],
    );

    await client.query(
      `UPDATE public.users
          SET failed_login_count = 0,
              locked_until = NULL,
              last_login_at = NOW()
        WHERE id = $1`,
      [userId],
    );

    if (suspiciousLoginDetected) {
      await enqueueNotification(client, {
        userId,
        channel: 'EMAIL',
        templateCode: 'SECURITY_SUSPICIOUS_LOGIN_ALERT',
        idempotencyKey: `suspicious-login:${sessionId}`,
        recipient: userRow.email,
        safePayload: { ipAddress: meta.ipAddress, userAgent: meta.userAgent },
      });
      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: roles[0] ?? 'USER',
        tenantUserId: userId,
        action: 'AUTH_SUSPICIOUS_LOGIN_DETECTED',
        targetType: 'user_session',
        targetId: sessionId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    } else if (!existingFamilyId) {
      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: roles[0] ?? 'USER',
        tenantUserId: userId,
        action: 'AUTH_LOGIN_SUCCEEDED',
        targetType: 'user_session',
        targetId: sessionId,
        afterState: { mfaVerified, roles },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });
    }

    const access = signAccessJwt({
      userId,
      sessionId,
      roles,
      mfaVerified,
      entitlementVersion: userRow.entitlement_version,
    });

    return {
      accessToken: access.token,
      accessTokenExpiresAt: access.expiresAt.toISOString(),
      refreshToken: rawRefreshToken,
      sessionId,
      user: {
        id: userRow.id,
        email: userRow.email,
        fullName: userRow.full_name,
        roles,
        mfaVerified,
        totpEnabled: userRow.totp_enabled,
        preferredCurrency: userRow.preferred_currency,
        referralCode: userRow.referral_code,
        entitlementVersion: userRow.entitlement_version,
      },
      suspiciousLoginDetected,
    };
  }
}
