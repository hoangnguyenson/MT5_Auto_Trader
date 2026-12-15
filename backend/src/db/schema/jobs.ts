import {
  boolean,
  foreignKey,
  index,
  integer,
  jsonb,
  pgTable,
  smallint,
  timestamp,
  uniqueIndex,
  uuid,
  varchar,
} from 'drizzle-orm/pg-core';
import { users } from './identity.ts';
import { devices } from './licensing.ts';
import { agents, mt5Accounts } from './mt5_agents.ts';
import { uuidv7 } from './utils.ts';

export const executionJobs = pgTable(
  'execution_jobs',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    agentId: uuid('agent_id').notNull(),
    deviceId: uuid('device_id').notNull(),
    mt5AccountId: uuid('mt5_account_id').notNull(),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull(),
    jobType: varchar('job_type', { length: 48 }).notNull(),
    strategyId: varchar('strategy_id', { length: 64 }).notNull().default('SYSTEM_CONTROL'),
    configVersion: integer('config_version').notNull().default(1),
    payload: jsonb('payload').$type<Record<string, unknown>>().notNull().default({}),
    status: varchar('status', { length: 24 }).notNull().default('CREATED'),
    attemptCount: smallint('attempt_count').notNull().default(0),
    maxAttempts: smallint('max_attempts').notNull().default(1),
    reconciliationRequired: boolean('reconciliation_required').notNull().default(false),
    reconciledAt: timestamp('reconciled_at', { withTimezone: true }),
    resultSummary: jsonb('result_summary').$type<Record<string, unknown>>(),
    errorCode: varchar('error_code', { length: 64 }),
    safeErrorMessage: varchar('safe_error_message', { length: 255 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    queuedAt: timestamp('queued_at', { withTimezone: true }),
    deliveredAt: timestamp('delivered_at', { withTimezone: true }),
    acknowledgedAt: timestamp('acknowledged_at', { withTimezone: true }),
    startedAt: timestamp('started_at', { withTimezone: true }),
    completedAt: timestamp('completed_at', { withTimezone: true }),
    expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_execution_jobs_id_user').on(t.id, t.userId),
    uniqueIndex('uq_execution_jobs_user_idempotency').on(t.userId, t.idempotencyKey),
    foreignKey({
      name: 'fk_execution_jobs_agent_tenant',
      columns: [t.agentId, t.userId],
      foreignColumns: [agents.id, agents.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_execution_jobs_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_execution_jobs_mt5_tenant',
      columns: [t.mt5AccountId, t.userId],
      foreignColumns: [mt5Accounts.id, mt5Accounts.userId],
    }).onDelete('restrict'),
    index('idx_execution_jobs_agent_status').on(t.agentId, t.status, t.createdAt),
  ],
);

export const executionJobEvents = pgTable(
  'execution_job_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    jobId: uuid('job_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    fromStatus: varchar('from_status', { length: 24 }),
    toStatus: varchar('to_status', { length: 24 }).notNull(),
    actorType: varchar('actor_type', { length: 24 }).notNull(),
    reason: varchar('reason', { length: 255 }),
    metadata: jsonb('metadata').$type<Record<string, unknown>>().notNull().default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_execution_job_events_job_tenant',
      columns: [t.jobId, t.userId],
      foreignColumns: [executionJobs.id, executionJobs.userId],
    }).onDelete('restrict'),
    index('idx_execution_job_events_job_created').on(t.jobId, t.createdAt),
  ],
);
