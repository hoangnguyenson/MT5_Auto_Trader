import { z } from 'zod';

export const passwordPolicySchema = z
  .string()
  .min(10, 'Password must be at least 10 characters long.')
  .max(128, 'Password must not exceed 128 characters.')
  .regex(/[A-Z]/, 'Password must contain at least one uppercase letter.')
  .regex(/[a-z]/, 'Password must contain at least one lowercase letter.')
  .regex(/[0-9]/, 'Password must contain at least one digit.')
  .regex(/[^A-Za-z0-9]/, 'Password must contain at least one special character.');

export const normalizedEmailSchema = z
  .string()
  .trim()
  .toLowerCase()
  .email('Invalid email address.')
  .max(255);

export const registerSchema = z.object({
  email: normalizedEmailSchema,
  password: passwordPolicySchema,
  fullName: z.string().trim().min(2).max(160),
  countryCode: z
    .string()
    .trim()
    .toUpperCase()
    .regex(/^[A-Z]{2}$/, 'countryCode must be an ISO 3166-1 alpha-2 code.')
    .default('VN'),
  preferredCurrency: z.enum(['VND', 'USD']).default('VND'),
  referralCode: z.string().trim().toUpperCase().max(24).optional(),
  acceptRiskDisclosure: z.literal(true, {
    errorMap: () => ({
      message:
        'You must explicitly acknowledge that automated trading involves financial risk before registering.',
    }),
  }),
});

export const verifyEmailSchema = z.object({
  token: z.string().trim().min(16).max(256),
});

export const resendVerificationSchema = z.object({
  email: normalizedEmailSchema,
});

export const loginSchema = z.object({
  email: normalizedEmailSchema,
  password: z.string().min(1).max(128),
  totpCode: z
    .string()
    .trim()
    .regex(/^\d{6}$/, 'TOTP code must be a 6-digit number.')
    .optional(),
});

export const refreshSchema = z.object({
  refreshToken: z.string().trim().min(16).max(256).optional(),
});

export const forgotPasswordSchema = z.object({
  email: normalizedEmailSchema,
});

export const resetPasswordSchema = z.object({
  token: z.string().trim().min(16).max(256),
  newPassword: passwordPolicySchema,
});

export const changePasswordSchema = z.object({
  currentPassword: z.string().min(1).max(128),
  newPassword: passwordPolicySchema,
});

export const totpCodeSchema = z.object({
  totpCode: z
    .string()
    .trim()
    .regex(/^\d{6}$/, 'TOTP code must be a 6-digit number.'),
});

export const mfaChallengeVerifySchema = z.object({
  mfaChallengeToken: z.string().trim().min(16).max(256),
  totpCode: z
    .string()
    .trim()
    .regex(/^\d{6}$/, 'TOTP code must be a 6-digit number.'),
});

export const disableTotpSchema = z.object({
  currentPassword: z.string().min(1).max(128),
  totpCode: z
    .string()
    .trim()
    .regex(/^\d{6}$/, 'TOTP code must be a 6-digit number.'),
});

export const googleCallbackSchema = z.object({
  code: z.string().trim().min(4).max(2048),
  state: z.string().trim().min(16).max(256),
  totpCode: z
    .string()
    .trim()
    .regex(/^\d{6}$/, 'TOTP code must be a 6-digit number.')
    .optional(),
  acceptRiskDisclosure: z.boolean().optional().default(true),
});

export const desktopHandoffInitSchema = z.object({
  handoffCode: z.string().trim().min(24).max(128),
  hwidSignalHash: z
    .string()
    .trim()
    .toLowerCase()
    .regex(/^[0-9a-f]{64}$/, 'hwidSignalHash must be a 64-char hex SHA-256 digest.'),
  provider: z.enum(['WEB_SESSION', 'GOOGLE', 'EMAIL']).default('WEB_SESSION'),
  requireEmailKey: z.boolean().default(false),
});

export const desktopHandoffCompleteSchema = z.object({
  handoffCode: z.string().trim().min(24).max(128),
});

export const desktopHandoffPollSchema = z.object({
  handoffCode: z.string().trim().min(24).max(128),
  hwidSignalHash: z
    .string()
    .trim()
    .toLowerCase()
    .regex(/^[0-9a-f]{64}$/),
});
