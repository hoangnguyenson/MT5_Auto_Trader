import {
  type AnyPgColumn,
  bigint,
  boolean,
  char,
  index,
  integer,
  pgTable,
  primaryKey,
  smallint,
  text,
  timestamp,
  uniqueIndex,
  uuid,
  varchar,
} from 'drizzle-orm/pg-core';
import { bytea, uuidv7 } from './utils.ts';

export const users = pgTable(
  'users',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    email: varchar('email', { length: 255 }).notNull().unique(),
    emailVerifiedAt: timestamp('email_verified_at', { withTimezone: true }),
    passwordHash: text('password_hash'),
    totpSecretEnc: bytea('totp_secret_enc'),
    totpEnabled: boolean('totp_enabled').notNull().default(false),
    status: varchar('status', { length: 24 }).notNull().default('PENDING_VERIFICATION'),
    entitlementVersion: integer('entitlement_version').notNull().default(1),
    failedLoginCount: smallint('failed_login_count').notNull().default(0),
    lockedUntil: timestamp('locked_until', { withTimezone: true }),
    lastLoginAt: timestamp('last_login_at', { withTimezone: true }),
    referredByUserId: uuid('referred_by_user_id').references((): AnyPgColumn => users.id, {
      onDelete: 'set null',
    }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    index('idx_users_status').on(t.status),
    index('idx_users_referred_by').on(t.referredByUserId),
  ],
);

export const userProfiles = pgTable('user_profiles', {
  userId: uuid('user_id')
    .primaryKey()
    .references(() => users.id, { onDelete: 'cascade' }),
  fullName: varchar('full_name', { length: 160 }).notNull(),
  countryCode: char('country_code', { length: 2 }).notNull().default('VN'),
  preferredCurrency: char('preferred_currency', { length: 3 }).notNull().default('VND'),
  locale: varchar('locale', { length: 10 }).notNull().default('vi-VN'),
  timezone: varchar('timezone', { length: 64 }).notNull().default('Asia/Ho_Chi_Minh'),
  referralCode: varchar('referral_code', { length: 24 }).notNull().unique(),
  affiliateExtensionSecondsAvailable: bigint('affiliate_extension_seconds_available', {
    mode: 'bigint',
  })
    .notNull()
    .default(0n),
  affiliateExtensionSecondsPending: bigint('affiliate_extension_seconds_pending', {
    mode: 'bigint',
  })
    .notNull()
    .default(0n),
  riskDisclosureAcceptedAt: timestamp('risk_disclosure_accepted_at', { withTimezone: true }),
  riskDisclosureVersion: varchar('risk_disclosure_version', { length: 16 }),
  telegramChatId: varchar('telegram_chat_id', { length: 64 }),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const roles = pgTable('roles', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  code: varchar('code', { length: 32 }).notNull().unique(),
  name: varchar('name', { length: 96 }).notNull(),
  description: text('description').notNull(),
  isSystem: boolean('is_system').notNull().default(true),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const permissions = pgTable(
  'permissions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    code: varchar('code', { length: 96 }).notNull().unique(),
    module: varchar('module', { length: 48 }).notNull(),
    description: text('description').notNull(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [index('idx_permissions_module').on(t.module)],
);

export const rolePermissions = pgTable(
  'role_permissions',
  {
    roleId: uuid('role_id')
      .notNull()
      .references(() => roles.id, { onDelete: 'cascade' }),
    permissionId: uuid('permission_id')
      .notNull()
      .references(() => permissions.id, { onDelete: 'cascade' }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [primaryKey({ columns: [t.roleId, t.permissionId] })],
);

export const userRoles = pgTable(
  'user_roles',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    roleId: uuid('role_id')
      .notNull()
      .references(() => roles.id, { onDelete: 'restrict' }),
    grantedByUserId: uuid('granted_by_user_id').references(() => users.id, {
      onDelete: 'set null',
    }),
    grantedReason: text('granted_reason'),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [uniqueIndex('uq_user_roles_user_role').on(t.userId, t.roleId)],
);

export const userSessions = pgTable(
  'user_sessions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    tokenFamilyId: uuid('token_family_id').notNull(),
    refreshTokenHash: char('refresh_token_hash', { length: 64 }).notNull().unique(),
    mfaVerified: boolean('mfa_verified').notNull().default(false),
    ipAddress: varchar('ip_address', { length: 64 }).notNull(),
    userAgent: varchar('user_agent', { length: 512 }).notNull(),
    expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
    lastUsedAt: timestamp('last_used_at', { withTimezone: true }).notNull().defaultNow(),
    revokedAt: timestamp('revoked_at', { withTimezone: true }),
    revokeReason: varchar('revoke_reason', { length: 64 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    index('idx_user_sessions_user_id').on(t.userId),
    index('idx_user_sessions_family').on(t.tokenFamilyId),
  ],
);

export const authVerificationTokens = pgTable(
  'auth_verification_tokens',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    tokenType: varchar('token_type', { length: 32 }).notNull(),
    tokenHash: char('token_hash', { length: 64 }).notNull().unique(),
    expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
    consumedAt: timestamp('consumed_at', { withTimezone: true }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [index('idx_auth_verif_user_type').on(t.userId, t.tokenType)],
);

export const desktopAuthHandoffs = pgTable('desktop_auth_handoffs', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  handoffCodeHash: char('handoff_code_hash', { length: 64 }).notNull().unique(),
  hwidSignalHash: char('hwid_signal_hash', { length: 64 }).notNull(),
  provider: varchar('provider', { length: 24 }).notNull(),
  requireEmailKey: boolean('require_email_key').notNull().default(false),
  status: varchar('status', { length: 20 }).notNull().default('PENDING'),
  completedUserId: uuid('completed_user_id').references(() => users.id, { onDelete: 'cascade' }),
  expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
  consumedAt: timestamp('consumed_at', { withTimezone: true }),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
});
