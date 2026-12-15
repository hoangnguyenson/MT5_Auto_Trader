import crypto from 'node:crypto';
import type { Express } from 'express';
import pg from 'pg';
import request from 'supertest';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { ensureLocalPg16 } from '../scripts/ensure_local_pg16.ts';
import { createApp } from '../src/app.ts';
import {
  clearCapturedOutboxForTest,
  getCapturedOutboxForTest,
} from '../src/common/mail_outbox.ts';
import { globalRateLimiter } from '../src/common/rate_limit.ts';
import { getDatabaseEnv } from '../src/config/env.ts';
import { verifyAuditHashChain } from '../src/db/audit.ts';
import { createAppDatabasePool, withPrivilegedContext } from '../src/db/client.ts';
import { rollbackAllMigrationsForTest, runMigrations } from '../src/db/migrate.ts';
import { uuidv7 } from '../src/db/schema/utils.ts';
import { seedDatabase } from '../src/db/seed.ts';
import { computeTotpCode } from '../src/security/crypto.ts';

function extractCookies(setCookieHeader: string[] | string | undefined): Record<string, string> {
  const list = Array.isArray(setCookieHeader)
    ? setCookieHeader
    : setCookieHeader
      ? [setCookieHeader]
      : [];
  const out: Record<string, string> = {};
  for (const raw of list) {
    const firstPart = raw.split(';')[0] ?? '';
    const eq = firstPart.indexOf('=');
    if (eq > 0) {
      out[firstPart.slice(0, eq).trim()] = decodeURIComponent(firstPart.slice(eq + 1).trim());
    }
  }
  return out;
}

describe('TASKS 04 & 05 — Authentication, Account Security, TOTP 2FA, RBAC & RLS Isolation', () => {
  let pool: pg.Pool;
  let app: Express;
  let lastPkceVerifierSeen = '';
  let mockGoogleEmail = 'oauth.trader@aurafx.vn';

  let aliceId = '';
  let aliceAccessToken = '';
  let aliceReferralCode = '';
  let bobId = '';
  let bobAccessToken = '';
  let superAdminId = '';
  let superAdminAccessToken = '';
  let superAdminTotpSecret = '';

  beforeAll(async () => {
    await ensureLocalPg16();
    const env = getDatabaseEnv();
    await rollbackAllMigrationsForTest(env.testMigrationDatabaseUrl);
    await runMigrations(env.testMigrationDatabaseUrl);

    pool = createAppDatabasePool(env.testAppDatabaseUrl, 16);
    await seedDatabase(pool);
    clearCapturedOutboxForTest();
    globalRateLimiter.resetAll();

    app = createApp({
      pool,
      frontendOrigins: ['http://localhost:5173'],
      googleVerifier: async ({ code, codeVerifier }) => {
        lastPkceVerifierSeen = codeVerifier;
        if (code !== 'valid-google-auth-code') {
          throw new Error('Invalid mock Google auth code');
        }
        return {
          googleSub: `google-sub-${mockGoogleEmail}`,
          email: mockGoogleEmail,
          emailVerified: true,
          fullName: 'Google PKCE Trader',
        };
      },
    });
  }, 45_000);

  afterAll(async () => {
    if (pool) {
      await pool.end();
    }
  });

  it('01. serves /health/live and /health/ready with X-Request-Id and rejects untrusted CORS origins', async () => {
    const live = await request(app).get('/health/live').set('X-Request-Id', 'req-health-001');
    expect(live.status).toBe(200);
    expect(live.headers['x-request-id']).toBe('req-health-001');
    expect(live.headers['content-security-policy']).toContain("default-src 'none'");

    const ready = await request(app).get('/health/ready');
    expect(ready.status).toBe(200);
    expect(ready.body.db).toBe('CONNECTED');

    const badCors = await request(app)
      .get('/health/live')
      .set('Origin', 'https://attacker.evil.invalid');
    expect(badCors.status).toBe(403);
    expect(badCors.body.error.code).toBe('CORS_ORIGIN_DENIED');
  });

  it('02. validates password complexity & mandatory risk disclosure, registers users, and links referral codes', async () => {
    const weak = await request(app).post('/api/v1/auth/register').send({
      email: 'alice@aurafx.vn',
      password: 'weak',
      fullName: 'Alice',
      acceptRiskDisclosure: true,
    });
    expect(weak.status).toBe(400);
    expect(weak.body.error.code).toBe('VALIDATION_ERROR');

    const noRisk = await request(app).post('/api/v1/auth/register').send({
      email: 'alice@aurafx.vn',
      password: 'StrongPassword#2026!',
      fullName: 'Alice Trader',
      acceptRiskDisclosure: false,
    });
    expect(noRisk.status).toBe(400);

    const regAlice = await request(app).post('/api/v1/auth/register').send({
      email: '  ALICE@aurafx.vn ',
      password: 'StrongPassword#2026!',
      fullName: 'Alice Trader',
      countryCode: 'VN',
      preferredCurrency: 'VND',
      acceptRiskDisclosure: true,
    });
    expect(regAlice.status).toBe(201);
    expect(regAlice.body.data.email).toBe('alice@aurafx.vn');
    expect(regAlice.body.data.status).toBe('PENDING_VERIFICATION');
    expect(JSON.stringify(regAlice.body)).not.toContain('password');
    expect(JSON.stringify(regAlice.body)).not.toContain('token');
    aliceId = regAlice.body.data.userId;

    const dup = await request(app).post('/api/v1/auth/register').send({
      email: 'alice@aurafx.vn',
      password: 'StrongPassword#2026!',
      fullName: 'Alice Clone',
      acceptRiskDisclosure: true,
    });
    expect(dup.status).toBe(409);
    expect(dup.body.error.code).toBe('EMAIL_ALREADY_REGISTERED');
  });

  it('03. blocks login before email verification and verifies email via single-use SHA-256 token', async () => {
    const preLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'alice@aurafx.vn',
      password: 'StrongPassword#2026!',
    });
    expect(preLogin.status).toBe(403);
    expect(preLogin.body.error.code).toBe('EMAIL_NOT_VERIFIED');

    const msgs = getCapturedOutboxForTest('alice@aurafx.vn', 'EMAIL_VERIFICATION');
    expect(msgs.length).toBe(1);
    const verifyToken = msgs[0]!.ephemeralTestVariables!.token!;

    const verified = await request(app)
      .post('/api/v1/auth/verify-email')
      .send({ token: verifyToken });
    expect(verified.status).toBe(200);
    expect(verified.body.data.verified).toBe(true);

    const replay = await request(app)
      .post('/api/v1/auth/verify-email')
      .send({ token: verifyToken });
    expect(replay.status).toBe(400);
    expect(replay.body.error.code).toBe('INVALID_OR_EXPIRED_TOKEN');
  });

  it('04. logs in with Argon2id, sets SameSite=Strict HttpOnly refresh cookie + CSRF cookie, and links Bob referral', async () => {
    const login1 = await request(app)
      .post('/api/v1/auth/login')
      .set('User-Agent', 'Chrome/131 Windows')
      .send({
        email: 'alice@aurafx.vn',
        password: 'StrongPassword#2026!',
      });
    expect(login1.status).toBe(200);
    expect(login1.body.data.accessToken).toBeTruthy();
    expect(login1.body.data.refreshToken).toBeUndefined();
    const rawSetCookies = (login1.headers['set-cookie'] as unknown as string[]).join('; ');
    expect(rawSetCookies).toContain('SameSite=Strict');
    expect(rawSetCookies).toContain('HttpOnly');

    aliceAccessToken = login1.body.data.accessToken;
    aliceReferralCode = login1.body.data.user.referralCode;

    const regBob = await request(app).post('/api/v1/auth/register').send({
      email: 'bob@aurafx.io',
      password: 'BobStrongPassword#2026!',
      fullName: 'Bob International',
      countryCode: 'US',
      preferredCurrency: 'USD',
      referralCode: aliceReferralCode,
      acceptRiskDisclosure: true,
    });
    expect(regBob.status).toBe(201);
    bobId = regBob.body.data.userId;

    const bobVerifyToken = getCapturedOutboxForTest('bob@aurafx.io', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: bobVerifyToken });

    const bobLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'bob@aurafx.io',
      password: 'BobStrongPassword#2026!',
    });
    expect(bobLogin.status).toBe(200);
    bobAccessToken = bobLogin.body.data.accessToken;

    await withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
      const refCheck = await client.query<{ referred_by_user_id: string }>(
        `SELECT referred_by_user_id FROM public.users WHERE id = $1`,
        [bobId],
      );
      expect(refCheck.rows[0]!.referred_by_user_id).toBe(aliceId);
    });
  });

  it('05. enforces CSRF on cookie refresh & logout (including bogus Bearer header), rotates tokens, and revokes family on reuse', async () => {
    const loginRes = await request(app).post('/api/v1/auth/login').send({
      email: 'alice@aurafx.vn',
      password: 'StrongPassword#2026!',
    });
    const cookies1 = extractCookies(loginRes.headers['set-cookie']);

    // Cookie logout without X-CSRF-Token MUST fail with 403 CSRF_TOKEN_INVALID
    const csrfBlockedLogout = await request(app)
      .post('/api/v1/auth/logout')
      .set('Cookie', [`aurafx_rt=${cookies1.aurafx_rt}`, `aurafx_csrf=${cookies1.aurafx_csrf}`]);
    expect(csrfBlockedLogout.status).toBe(403);
    expect(csrfBlockedLogout.body.error.code).toBe('CSRF_TOKEN_INVALID');

    // Cookie logout with bogus Authorization: Bearer header MUST fail 401 (never bypass CSRF!)
    const bogusBearerLogout = await request(app)
      .post('/api/v1/auth/logout')
      .set('Authorization', 'Bearer bogus.invalid.token')
      .set('Cookie', [`aurafx_rt=${cookies1.aurafx_rt}`, `aurafx_csrf=${cookies1.aurafx_csrf}`]);
    expect(bogusBearerLogout.status).toBe(401);

    // Cookie refresh with evil Referer MUST fail 403 CSRF_ORIGIN_DENIED
    const badRefererRefresh = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Referer', 'https://evil.invalid/attack')
      .set('Cookie', [`aurafx_rt=${cookies1.aurafx_rt}`, `aurafx_csrf=${cookies1.aurafx_csrf}`])
      .set('X-CSRF-Token', cookies1.aurafx_csrf!);
    expect(badRefererRefresh.status).toBe(403);
    expect(badRefererRefresh.body.error.code).toBe('CSRF_ORIGIN_DENIED');

    // Valid CSRF rotates rt1 -> rt2
    const rotated = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Origin', 'http://localhost:5173')
      .set('Cookie', [`aurafx_rt=${cookies1.aurafx_rt}`, `aurafx_csrf=${cookies1.aurafx_csrf}`])
      .set('X-CSRF-Token', cookies1.aurafx_csrf!)
      .send({});
    expect(rotated.status).toBe(200);
    const cookies2 = extractCookies(rotated.headers['set-cookie']);
    expect(cookies2.aurafx_rt).not.toBe(cookies1.aurafx_rt);

    // Replaying already-rotated rt1 revokes entire family
    const reuseAttempt = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Cookie', [`aurafx_rt=${cookies1.aurafx_rt}`, `aurafx_csrf=${cookies1.aurafx_csrf}`])
      .set('X-CSRF-Token', cookies1.aurafx_csrf!)
      .send({});
    expect(reuseAttempt.status).toBe(401);
    expect(reuseAttempt.body.error.code).toBe('REFRESH_TOKEN_REUSE_DETECTED');

    const compromisedFollowup = await request(app)
      .post('/api/v1/auth/refresh')
      .set('Cookie', [`aurafx_rt=${cookies2.aurafx_rt}`, `aurafx_csrf=${cookies2.aurafx_csrf}`])
      .set('X-CSRF-Token', cookies2.aurafx_csrf!)
      .send({});
    expect(compromisedFollowup.status).toBe(401);
  });

  it('06. locks account after 5 failed login attempts and unlocks cleanly via forgot/reset password flow', async () => {
    globalRateLimiter.resetAll();
    for (let i = 1; i <= 4; i += 1) {
      const fail = await request(app).post('/api/v1/auth/login').send({
        email: 'bob@aurafx.io',
        password: `WrongPass#${i}!`,
      });
      expect(fail.status).toBe(401);
    }

    const fifth = await request(app).post('/api/v1/auth/login').send({
      email: 'bob@aurafx.io',
      password: 'WrongPass#5!',
    });
    expect(fifth.status).toBe(423);
    expect(fifth.body.error.code).toBe('ACCOUNT_LOCKED');

    const forgot = await request(app)
      .post('/api/v1/auth/forgot-password')
      .send({ email: 'bob@aurafx.io' });
    expect(forgot.status).toBe(200);

    const resetToken = getCapturedOutboxForTest('bob@aurafx.io', 'PASSWORD_RESET').at(-1)!
      .ephemeralTestVariables!.token!;

    const resetRes = await request(app).post('/api/v1/auth/reset-password').send({
      token: resetToken,
      newPassword: 'BobNewResetPassword#2026!',
    });
    expect(resetRes.status).toBe(200);

    const oldSessionMe = await request(app)
      .get('/api/v1/users/me')
      .set('Authorization', `Bearer ${bobAccessToken}`);
    expect(oldSessionMe.status).toBe(401);

    const relogin = await request(app).post('/api/v1/auth/login').send({
      email: 'bob@aurafx.io',
      password: 'BobNewResetPassword#2026!',
    });
    expect(relogin.status).toBe(200);
    bobAccessToken = relogin.body.data.accessToken;
  });

  it('07. protects /users/me and /users/me/sessions against cross-tenant IDOR', async () => {
    const aliceRelogin = await request(app).post('/api/v1/auth/login').send({
      email: 'alice@aurafx.vn',
      password: 'StrongPassword#2026!',
    });
    aliceAccessToken = aliceRelogin.body.data.accessToken;
    const aliceSessionId = aliceRelogin.body.data.sessionId as string;

    const me = await request(app)
      .get('/api/v1/users/me')
      .set('Authorization', `Bearer ${aliceAccessToken}`);
    expect(me.status).toBe(200);
    expect(me.body.data.email).toBe('alice@aurafx.vn');

    const patch = await request(app)
      .patch('/api/v1/users/me')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ fullName: 'Alice Pro VIP', telegramChatId: '@alice_fx' });
    expect(patch.status).toBe(200);

    const idorDelete = await request(app)
      .delete(`/api/v1/users/me/sessions/${aliceSessionId}`)
      .set('Authorization', `Bearer ${bobAccessToken}`);
    expect(idorDelete.status).toBe(404);
  });

  it('08. enforces TOTP 2FA on password login AND Google OAuth callback, locks out 5 bad TOTP guesses, and supports disable on normal USER', async () => {
    globalRateLimiter.resetAll();
    const setup = await request(app)
      .post('/api/v1/auth/mfa/totp/setup')
      .set('Authorization', `Bearer ${aliceAccessToken}`);
    expect(setup.status).toBe(200);
    const secret = setup.body.data.secretBase32 as string;

    const code1 = computeTotpCode(secret);
    const enable = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ totpCode: code1 });
    expect(enable.status).toBe(200);
    aliceAccessToken = enable.body.data.accessToken;

    // [HIGH-T04-01] Google OAuth callback for existing TOTP-enabled Alice MUST NOT bypass 2FA!
    mockGoogleEmail = 'alice@aurafx.vn';
    const gStart = await request(app).get('/api/v1/auth/google/start');
    const gCallbackNoTotp = await request(app).post('/api/v1/auth/google/callback').send({
      code: 'valid-google-auth-code',
      state: gStart.body.data.state,
    });
    expect(gCallbackNoTotp.status).toBe(401);
    expect(gCallbackNoTotp.body.error.code).toBe('MFA_TOTP_REQUIRED');
    const mfaChallengeToken = gCallbackNoTotp.body.error.details.mfaChallengeToken as string;
    expect(mfaChallengeToken).toBeTruthy();

    // Completing 2-step OAuth MFA challenge with valid step +1 TOTP code succeeds!
    const codeStepPlus1 = computeTotpCode(secret, Date.now(), 1);
    const challengeDone = await request(app).post('/api/v1/auth/mfa/totp/challenge').send({
      mfaChallengeToken,
      totpCode: codeStepPlus1,
    });
    expect(challengeDone.status).toBe(200);
    expect(challengeDone.body.data.user.mfaVerified).toBe(true);
    aliceAccessToken = challengeDone.body.data.accessToken;

    // [HIGH-T04-02] 5 invalid TOTP guesses during login lock the account (423 ACCOUNT_LOCKED)!
    for (let i = 1; i <= 4; i += 1) {
      const badTotp = await request(app).post('/api/v1/auth/login').send({
        email: 'alice@aurafx.vn',
        password: 'StrongPassword#2026!',
        totpCode: '000000',
      });
      expect(badTotp.status).toBe(401);
    }
    const fifthBadTotp = await request(app).post('/api/v1/auth/login').send({
      email: 'alice@aurafx.vn',
      password: 'StrongPassword#2026!',
      totpCode: '000000',
    });
    expect(fifthBadTotp.status).toBe(423);
    expect(fifthBadTotp.body.error.code).toBe('ACCOUNT_LOCKED');

    // Clear lockout for subsequent tests via password reset or privileged unlock check, then disable TOTP on normal USER
    await withPrivilegedContext(pool, 'SYSTEM', aliceId, async ({ client }) => {
      await client.query(
        `UPDATE public.users SET failed_login_count = 0, locked_until = NULL WHERE id = $1`,
        [aliceId],
      );
    });

    const codeStepMinus1 = computeTotpCode(secret, Date.now(), -1);
    const disabled = await request(app)
      .post('/api/v1/auth/mfa/totp/disable')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({
        currentPassword: 'StrongPassword#2026!',
        totpCode: codeStepMinus1,
      });
    expect(disabled.status).toBe(200);
  });

  it('09. completes brand-new Google OAuth 2.0 PKCE S256 registration and PostgreSQL desktop auth handoff', async () => {
    globalRateLimiter.resetAll();
    mockGoogleEmail = 'oauth.trader@aurafx.vn';
    const start = await request(app).get('/api/v1/auth/google/start');
    expect(start.status).toBe(200);
    expect(start.body.data.authorizationUrl).toContain('code_challenge_method=S256');
    const state = start.body.data.state as string;

    const cb = await request(app).post('/api/v1/auth/google/callback').send({
      code: 'valid-google-auth-code',
      state,
      acceptRiskDisclosure: true,
    });
    expect(cb.status).toBe(200);
    expect(cb.body.data.user.email).toBe('oauth.trader@aurafx.vn');
    expect(lastPkceVerifierSeen.length).toBeGreaterThanOrEqual(32);

    const handoffCode = 'DESKTOP-HANDOFF-CODE-SECURE-2026-XYZ';
    const hwidHash = crypto.createHash('sha256').update('win11-pc-01').digest('hex');

    const init = await request(app).post('/api/v1/auth/desktop-handoff/init').send({
      handoffCode,
      hwidSignalHash: hwidHash,
      provider: 'WEB_SESSION',
    });
    expect(init.status).toBe(201);

    const complete = await request(app)
      .post('/api/v1/auth/desktop-handoff/complete')
      .set('Authorization', `Bearer ${aliceAccessToken}`)
      .send({ handoffCode });
    expect(complete.status).toBe(200);

    const authPoll = await request(app).post('/api/v1/auth/desktop-handoff/poll').send({
      handoffCode,
      hwidSignalHash: hwidHash,
    });
    expect(authPoll.status).toBe(200);
    expect(authPoll.body.data.status).toBe('AUTHENTICATED');
  });

  it('10. enforces RBAC (403 on USER) and requires active Admin TOTP MFA on ALL /admin/* reads & mutations (HIGH-T05-01)', async () => {
    globalRateLimiter.resetAll();

    const userDenied = await request(app)
      .get('/api/v1/admin/users')
      .set('Authorization', `Bearer ${aliceAccessToken}`);
    expect(userDenied.status).toBe(403);
    expect(userDenied.body.error.code).toBe('FORBIDDEN_ROLE');

    const regAdmin = await request(app).post('/api/v1/auth/register').send({
      email: 'root.admin@aurafx.vn',
      password: 'SuperAdminPassword#2026!',
      fullName: 'Root Super Admin',
      acceptRiskDisclosure: true,
    });
    superAdminId = regAdmin.body.data.userId;

    const adminVerifyTok = getCapturedOutboxForTest('root.admin@aurafx.vn', 'EMAIL_VERIFICATION')[0]!
      .ephemeralTestVariables!.token!;
    await request(app).post('/api/v1/auth/verify-email').send({ token: adminVerifyTok });

    await withPrivilegedContext(pool, 'SYSTEM', superAdminId, async ({ client }) => {
      await client.query(
        `INSERT INTO public.user_roles (id, user_id, role_id, granted_reason)
         SELECT $1, $2, r.id, 'Bootstrap platform SUPER_ADMIN'
           FROM public.roles r
          WHERE r.code = 'SUPER_ADMIN'`,
        [uuidv7(), superAdminId],
      );
    });

    const adminLoginNoMfa = await request(app).post('/api/v1/auth/login').send({
      email: 'root.admin@aurafx.vn',
      password: 'SuperAdminPassword#2026!',
    });
    expect(adminLoginNoMfa.status).toBe(200);
    superAdminAccessToken = adminLoginNoMfa.body.data.accessToken;

    // Even read-only GET /api/v1/admin/users MUST be blocked with 403 ADMIN_MFA_REQUIRED when mfaVerified=false!
    const mfaBlockedRead = await request(app)
      .get('/api/v1/admin/users?q=alice')
      .set('Authorization', `Bearer ${superAdminAccessToken}`);
    expect(mfaBlockedRead.status).toBe(403);
    expect(mfaBlockedRead.body.error.code).toBe('ADMIN_MFA_REQUIRED');

    // Enable TOTP 2FA on SUPER_ADMIN -> upgrades session to mfaVerified = true
    const setupAdminTotp = await request(app)
      .post('/api/v1/auth/mfa/totp/setup')
      .set('Authorization', `Bearer ${superAdminAccessToken}`);
    superAdminTotpSecret = setupAdminTotp.body.data.secretBase32;

    const enableAdminTotp = await request(app)
      .post('/api/v1/auth/mfa/totp/enable')
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({ totpCode: computeTotpCode(superAdminTotpSecret) });
    expect(enableAdminTotp.status).toBe(200);
    superAdminAccessToken = enableAdminTotp.body.data.accessToken;

    // Now GET /api/v1/admin/users succeeds, and wildcard `%` search does not match arbitrary users
    const listUsers = await request(app)
      .get('/api/v1/admin/users?q=alice')
      .set('Authorization', `Bearer ${superAdminAccessToken}`);
    expect(listUsers.status).toBe(200);
    expect(listUsers.body.data.users.length).toBe(1);

    const wildcardSearch = await request(app)
      .get('/api/v1/admin/users?q=%25%25%25')
      .set('Authorization', `Bearer ${superAdminAccessToken}`);
    expect(wildcardSearch.status).toBe(200);
    expect(wildcardSearch.body.data.users.length).toBe(0);

    // SUPER_ADMIN is forbidden from disabling TOTP 2FA (403 ADMIN_MFA_MANDATORY)!
    const forbidAdminDisableMfa = await request(app)
      .post('/api/v1/auth/mfa/totp/disable')
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({
        currentPassword: 'SuperAdminPassword#2026!',
        totpCode: computeTotpCode(superAdminTotpSecret, Date.now(), 1),
      });
    expect(forbidAdminDisableMfa.status).toBe(403);
    expect(forbidAdminDisableMfa.body.error.code).toBe('ADMIN_MFA_MANDATORY');
  });

  it('11. protects last active SUPER_ADMIN against role removal & self-deactivation, audits suspension, and keeps hash chain valid', async () => {
    const lastSuperRoleBlock = await request(app)
      .delete(`/api/v1/admin/users/${superAdminId}/roles/SUPER_ADMIN`)
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({ justification: 'Attempt accidental lockout' });
    expect(lastSuperRoleBlock.status).toBe(409);
    expect(lastSuperRoleBlock.body.error.code).toBe('LAST_SUPER_ADMIN_PROTECTED');

    // Last active SUPER_ADMIN self-deactivation MUST also be blocked (409 LAST_SUPER_ADMIN_PROTECTED)!
    const lastSuperDeactivateBlock = await request(app)
      .post('/api/v1/users/me/deactivate')
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({ currentPassword: 'SuperAdminPassword#2026!' });
    expect(lastSuperDeactivateBlock.status).toBe(409);
    expect(lastSuperDeactivateBlock.body.error.code).toBe('LAST_SUPER_ADMIN_PROTECTED');

    const grantAdmin = await request(app)
      .post(`/api/v1/admin/users/${aliceId}/roles`)
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({
        roleCode: 'ADMIN',
        justification: 'Promoted Alice to Operations Administrator',
        ticketReference: 'SEC-101',
      });
    expect(grantAdmin.status).toBe(200);

    const suspendBob = await request(app)
      .post(`/api/v1/admin/users/${bobId}/suspend`)
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({
        justification: 'Chargeback investigation hold',
        ticketReference: 'RISK-202',
      });
    expect(suspendBob.status).toBe(200);

    const bobBlocked = await request(app)
      .get('/api/v1/users/me')
      .set('Authorization', `Bearer ${bobAccessToken}`);
    expect(bobBlocked.status).toBe(403);
    expect(bobBlocked.body.error.code).toBe('ACCOUNT_SUSPENDED');

    const reactivateBob = await request(app)
      .post(`/api/v1/admin/users/${bobId}/reactivate`)
      .set('Authorization', `Bearer ${superAdminAccessToken}`)
      .send({ justification: 'Investigation cleared' });
    expect(reactivateBob.status).toBe(200);

    const bobFreshLogin = await request(app).post('/api/v1/auth/login').send({
      email: 'bob@aurafx.io',
      password: 'BobNewResetPassword#2026!',
    });
    const bobFreshJwt = bobFreshLogin.body.data.accessToken as string;

    const selfDeactivate = await request(app)
      .post('/api/v1/users/me/deactivate')
      .set('Authorization', `Bearer ${bobFreshJwt}`)
      .send({ currentPassword: 'BobNewResetPassword#2026!', reason: 'Closing test account' });
    expect(selfDeactivate.status).toBe(200);

    const chain = await verifyAuditHashChain(pool);
    expect(chain.valid).toBe(true);
    expect(chain.totalEntries).toBeGreaterThanOrEqual(18);
  });
});
