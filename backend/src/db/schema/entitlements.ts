import { sql } from 'drizzle-orm';
import {
  boolean,
  foreignKey,
  integer,
  jsonb,
  numeric,
  pgTable,
  smallint,
  text,
  timestamp,
  uniqueIndex,
  uuid,
  varchar,
} from 'drizzle-orm/pg-core';
import { plans, subscriptions } from './billing.ts';
import { users } from './identity.ts';
import { uuidv7 } from './utils.ts';

export const entitlementFeatures = pgTable('entitlement_features', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  code: varchar('code', { length: 64 }).notNull().unique(),
  name: varchar('name', { length: 120 }).notNull(),
  description: text('description').notNull(),
  valueType: varchar('value_type', { length: 24 }).notNull(),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
});

export const entitlements = pgTable(
  'entitlements',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    planId: uuid('plan_id')
      .notNull()
      .references(() => plans.id, { onDelete: 'cascade' }),
    featureId: uuid('feature_id')
      .notNull()
      .references(() => entitlementFeatures.id, { onDelete: 'restrict' }),
    boolValue: boolean('bool_value'),
    intValue: integer('int_value'),
    decimalValue: numeric('decimal_value', { precision: 12, scale: 4 }),
    jsonValue: jsonb('json_value'),
    stringValue: varchar('string_value', { length: 64 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [uniqueIndex('uq_entitlements_plan_feature').on(t.planId, t.featureId)],
);

export const subscriptionEntitlementSnapshots = pgTable(
  'subscription_entitlement_snapshots',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    subscriptionId: uuid('subscription_id'),
    entitlementVersion: integer('entitlement_version').notNull(),
    effectiveStatus: varchar('effective_status', { length: 28 }).notNull(),
    canExecuteNewTrades: boolean('can_execute_new_trades').notNull(),
    allowDemoMt5: boolean('allow_demo_mt5').notNull(),
    allowRealMt5: boolean('allow_real_mt5').notNull(),
    maxDemoMt5Accounts: smallint('max_demo_mt5_accounts').notNull(),
    maxRealMt5Accounts: smallint('max_real_mt5_accounts').notNull(),
    maxActivatedDevices: smallint('max_activated_devices').notNull(),
    maxExecutionAgents: smallint('max_execution_agents').notNull(),
    maxLotSize: numeric('max_lot_size', { precision: 8, scale: 2 }),
    allowedStrategies: jsonb('allowed_strategies').$type<string[]>().notNull(),
    allowedCategories: jsonb('allowed_categories').$type<string[]>().notNull(),
    allowAi18d: boolean('allow_ai_18d').notNull(),
    allowPropFirmShield: boolean('allow_prop_firm_shield').notNull(),
    maxBacktestDays: integer('max_backtest_days').notNull(),
    supportTier: varchar('support_tier', { length: 24 }).notNull(),
    compiledFeatures: jsonb('compiled_features').$type<Record<string, unknown>>().notNull(),
    validFrom: timestamp('valid_from', { withTimezone: true }).notNull(),
    validUntil: timestamp('valid_until', { withTimezone: true }),
    isCurrent: boolean('is_current').notNull().default(true),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_ent_snapshots_user_ver').on(t.userId, t.entitlementVersion),
    uniqueIndex('uq_entitlement_snapshot_current')
      .on(t.userId)
      .where(sql`${t.isCurrent} = TRUE`),
    foreignKey({
      name: 'fk_ent_snapshots_sub_tenant',
      columns: [t.subscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
  ],
);
