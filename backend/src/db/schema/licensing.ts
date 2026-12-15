import { sql } from 'drizzle-orm';
import {
  boolean,
  char,
  foreignKey,
  index,
  jsonb,
  pgTable,
  smallint,
  text,
  timestamp,
  uniqueIndex,
  uuid,
  varchar,
} from 'drizzle-orm/pg-core';
import { subscriptions } from './billing.ts';
import { users } from './identity.ts';
import { uuidv7 } from './utils.ts';

export const licenses = pgTable(
  'licenses',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    currentSubscriptionId: uuid('current_subscription_id'),
    licenseCode: varchar('license_code', { length: 32 }).notNull().unique(),
    isPrimary: boolean('is_primary').notNull().default(true),
    status: varchar('status', { length: 24 }).notNull().default('ACTIVE'),
    maxDevices: smallint('max_devices').notNull().default(1),
    deviceReplacementsUsedMonth: smallint('device_replacements_used_month').notNull().default(0),
    replacementWindowMonth: char('replacement_window_month', { length: 7 }),
    revokedAt: timestamp('revoked_at', { withTimezone: true }),
    revokedReason: varchar('revoked_reason', { length: 255 }),
    expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
    lastValidatedAt: timestamp('last_validated_at', { withTimezone: true }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_licenses_id_user').on(t.id, t.userId),
    uniqueIndex('uq_licenses_primary_per_user')
      .on(t.userId)
      .where(sql`${t.isPrimary} = TRUE`),
    foreignKey({
      name: 'fk_licenses_subscription_tenant',
      columns: [t.currentSubscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
  ],
);

export const licenseEvents = pgTable(
  'license_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    licenseId: uuid('license_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    subscriptionId: uuid('subscription_id'),
    eventType: varchar('event_type', { length: 48 }).notNull(),
    fromStatus: varchar('from_status', { length: 24 }),
    toStatus: varchar('to_status', { length: 24 }).notNull(),
    metadata: jsonb('metadata').$type<Record<string, unknown>>().notNull().default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_license_events_license_tenant',
      columns: [t.licenseId, t.userId],
      foreignColumns: [licenses.id, licenses.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_license_events_sub_tenant',
      columns: [t.subscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
    index('idx_license_events_license_created').on(t.licenseId, t.createdAt),
  ],
);

export const devices = pgTable(
  'devices',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    deviceLabel: varchar('device_label', { length: 120 }).notNull(),
    publicKeyPem: text('public_key_pem').notNull(),
    publicKeyFingerprint: char('public_key_fingerprint', { length: 64 }).notNull().unique(),
    hwidSignalHash: char('hwid_signal_hash', { length: 64 }).notNull(),
    osVersion: varchar('os_version', { length: 96 }).notNull(),
    status: varchar('status', { length: 24 }).notNull().default('ACTIVE'),
    lastIp: varchar('last_ip', { length: 64 }),
    lastSeenAt: timestamp('last_seen_at', { withTimezone: true }),
    deactivatedAt: timestamp('deactivated_at', { withTimezone: true }),
    revokedAt: timestamp('revoked_at', { withTimezone: true }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_devices_id_user').on(t.id, t.userId),
    index('idx_devices_user_status').on(t.userId, t.status),
  ],
);

export const deviceSessions = pgTable(
  'device_sessions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    deviceId: uuid('device_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    tokenFamilyId: uuid('token_family_id').notNull(),
    refreshTokenHash: char('refresh_token_hash', { length: 64 }).notNull().unique(),
    ipAddress: varchar('ip_address', { length: 64 }).notNull(),
    expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
    lastRefreshedAt: timestamp('last_refreshed_at', { withTimezone: true }).notNull().defaultNow(),
    revokedAt: timestamp('revoked_at', { withTimezone: true }),
    revokeReason: varchar('revoke_reason', { length: 64 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_device_sessions_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('cascade'),
    index('idx_device_sessions_device').on(t.deviceId),
  ],
);

export const licenseActivations = pgTable(
  'license_activations',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    licenseId: uuid('license_id').notNull(),
    deviceId: uuid('device_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    status: varchar('status', { length: 24 }).notNull().default('ACTIVE'),
    activatedAt: timestamp('activated_at', { withTimezone: true }).notNull().defaultNow(),
    lastRevalidatedAt: timestamp('last_revalidated_at', { withTimezone: true })
      .notNull()
      .defaultNow(),
    deactivatedAt: timestamp('deactivated_at', { withTimezone: true }),
    revokedAt: timestamp('revoked_at', { withTimezone: true }),
    terminationReason: varchar('termination_reason', { length: 160 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_license_activations_id_user').on(t.id, t.userId),
    uniqueIndex('uq_license_activations_active_pair')
      .on(t.licenseId, t.deviceId)
      .where(sql`${t.status} = 'ACTIVE'`),
    foreignKey({
      name: 'fk_license_activations_license_tenant',
      columns: [t.licenseId, t.userId],
      foreignColumns: [licenses.id, licenses.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_license_activations_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('restrict'),
    index('idx_license_activations_license_status').on(t.licenseId, t.status),
  ],
);

export const deviceEvents = pgTable(
  'device_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    deviceId: uuid('device_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    licenseId: uuid('license_id'),
    eventType: varchar('event_type', { length: 48 }).notNull(),
    ipAddress: varchar('ip_address', { length: 64 }),
    metadata: jsonb('metadata').$type<Record<string, unknown>>().notNull().default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_device_events_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_device_events_license_tenant',
      columns: [t.licenseId, t.userId],
      foreignColumns: [licenses.id, licenses.userId],
    }).onDelete('restrict'),
    index('idx_device_events_device_created').on(t.deviceId, t.createdAt),
  ],
);
