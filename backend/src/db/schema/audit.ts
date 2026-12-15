import {
  bigint,
  boolean,
  char,
  index,
  jsonb,
  pgTable,
  smallint,
  text,
  timestamp,
  uuid,
  varchar,
} from 'drizzle-orm/pg-core';
import { users } from './identity.ts';
import { uuidv7 } from './utils.ts';

/**
 * Append-only SHA-256 hash-chained audit ledger.
 * `seq_no`, `prev_hash`, and `entry_hash` are assigned atomically inside the
 * `app_audit_definer` (`SECURITY DEFINER`) `BEFORE INSERT` trigger after acquiring
 * `pg_advisory_xact_lock(2026121101)` (`CRIT-01` remediated).
 */
export const auditLogs = pgTable(
  'audit_logs',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    seqNo: bigint('seq_no', { mode: 'bigint' }).notNull().unique(),
    actorUserId: uuid('actor_user_id'),
    actorRole: varchar('actor_role', { length: 24 }).notNull(),
    tenantUserId: uuid('tenant_user_id'),
    action: varchar('action', { length: 96 }).notNull(),
    targetType: varchar('target_type', { length: 48 }).notNull(),
    targetId: varchar('target_id', { length: 128 }).notNull(),
    reason: text('reason'),
    beforeState: jsonb('before_state').$type<Record<string, unknown>>(),
    afterState: jsonb('after_state').$type<Record<string, unknown>>(),
    metadata: jsonb('metadata').$type<Record<string, unknown>>().notNull().default({}),
    ipAddress: varchar('ip_address', { length: 64 }),
    userAgent: varchar('user_agent', { length: 512 }),
    requestId: varchar('request_id', { length: 64 }).notNull(),
    prevHash: char('prev_hash', { length: 64 }).notNull(),
    entryHash: char('entry_hash', { length: 64 }).notNull().unique(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    index('idx_audit_logs_tenant_created').on(t.tenantUserId, t.createdAt),
    index('idx_audit_logs_actor_created').on(t.actorUserId, t.createdAt),
  ],
);

export const adminActions = pgTable(
  'admin_actions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    auditLogId: uuid('audit_log_id')
      .notNull()
      .unique()
      .references(() => auditLogs.id, { onDelete: 'restrict' }),
    adminUserId: uuid('admin_user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    adminRole: varchar('admin_role', { length: 24 }).notNull(),
    targetUserId: uuid('target_user_id').references(() => users.id, { onDelete: 'restrict' }),
    actionCategory: varchar('action_category', { length: 48 }).notNull(),
    actionCode: varchar('action_code', { length: 64 }).notNull(),
    targetEntity: varchar('target_entity', { length: 48 }).notNull(),
    targetEntityId: varchar('target_entity_id', { length: 128 }).notNull(),
    justification: text('justification').notNull(),
    ticketReference: varchar('ticket_reference', { length: 64 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [index('idx_admin_actions_target_created').on(t.targetUserId, t.createdAt)],
);

export const notifications = pgTable(
  'notifications',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    channel: varchar('channel', { length: 24 }).notNull(),
    templateCode: varchar('template_code', { length: 64 }).notNull(),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull().unique(),
    recipient: varchar('recipient', { length: 255 }).notNull(),
    payload: jsonb('payload').$type<Record<string, unknown>>().notNull().default({}),
    status: varchar('status', { length: 24 }).notNull().default('PENDING'),
    attemptCount: smallint('attempt_count').notNull().default(0),
    sentAt: timestamp('sent_at', { withTimezone: true }),
    lastError: varchar('last_error', { length: 255 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [index('idx_notifications_user_created').on(t.userId, t.createdAt)],
);

export const agentReleases = pgTable('agent_releases', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  version: varchar('version', { length: 32 }).notNull().unique(),
  minProtocolVersion: smallint('min_protocol_version').notNull().default(1),
  downloadUrl: varchar('download_url', { length: 512 }).notNull(),
  sha256Checksum: char('sha256_checksum', { length: 64 }).notNull(),
  sizeBytes: bigint('size_bytes', { mode: 'bigint' }).notNull(),
  ed25519Signature: text('ed25519_signature').notNull(),
  releaseNotes: text('release_notes').notNull(),
  isMandatory: boolean('is_mandatory').notNull().default(false),
  isActive: boolean('is_active').notNull().default(true),
  publishedByUserId: uuid('published_by_user_id').references(() => users.id, {
    onDelete: 'restrict',
  }),
  publishedAt: timestamp('published_at', { withTimezone: true }).notNull().defaultNow(),
});
