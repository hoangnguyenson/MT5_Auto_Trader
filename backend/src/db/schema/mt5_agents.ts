import { sql } from 'drizzle-orm';
import {
  bigint,
  boolean,
  foreignKey,
  index,
  integer,
  jsonb,
  numeric,
  pgTable,
  smallint,
  timestamp,
  uniqueIndex,
  uuid,
  varchar,
} from 'drizzle-orm/pg-core';
import { users } from './identity.ts';
import { devices, licenseActivations, licenses } from './licensing.ts';
import { uuidv7 } from './utils.ts';

export const agents = pgTable(
  'agents',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    deviceId: uuid('device_id').notNull(),
    licenseActivationId: uuid('license_activation_id'),
    agentInstanceKey: varchar('agent_instance_key', { length: 64 }).notNull().default('primary'),
    agentVersion: varchar('agent_version', { length: 32 }).notNull(),
    protocolVersion: smallint('protocol_version').notNull().default(1),
    status: varchar('status', { length: 24 }).notNull().default('OFFLINE'),
    mt5TerminalRunning: boolean('mt5_terminal_running').notNull().default(false),
    brokerConnected: boolean('broker_connected').notNull().default(false),
    algoTradingEnabled: boolean('algo_trading_enabled').notNull().default(false),
    shutdownPolicy: varchar('shutdown_policy', { length: 32 })
      .notNull()
      .default('DRAIN_AND_PROTECT'),
    lastHeartbeatAt: timestamp('last_heartbeat_at', { withTimezone: true }),
    lastErrorCode: varchar('last_error_code', { length: 64 }),
    lastErrorMessage: varchar('last_error_message', { length: 255 }),
    connectionMetadata: jsonb('connection_metadata')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_agents_id_user').on(t.id, t.userId),
    uniqueIndex('uq_agents_device_instance').on(t.deviceId, t.agentInstanceKey),
    foreignKey({
      name: 'fk_agents_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_agents_activation_tenant',
      columns: [t.licenseActivationId, t.userId],
      foreignColumns: [licenseActivations.id, licenseActivations.userId],
    }),
    index('idx_agents_user_status').on(t.userId, t.status),
  ],
);

/**
 * Customer MT5 account metadata ONLY.
 * Zero password columns by design (ADR-004: Zero Cloud Custody of MT5 Trading Passwords).
 */
export const mt5Accounts = pgTable(
  'mt5_accounts',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    agentId: uuid('agent_id'),
    deviceId: uuid('device_id'),
    licenseId: uuid('license_id'),
    mt5Login: varchar('mt5_login', { length: 24 }).notNull(),
    brokerName: varchar('broker_name', { length: 96 }).notNull(),
    brokerServer: varchar('broker_server', { length: 128 }).notNull(),
    accountMode: varchar('account_mode', { length: 12 }).notNull(),
    accountCurrency: varchar('account_currency', { length: 10 }).notNull().default('USD'),
    isPropFirm: boolean('is_prop_firm').notNull().default(false),
    propFirmProfile: varchar('prop_firm_profile', { length: 32 }).notNull().default('AUTO_DETECT'),
    status: varchar('status', { length: 24 }).notNull().default('PENDING_AGENT_PROOF'),
    ownershipVerifiedAt: timestamp('ownership_verified_at', { withTimezone: true }),
    connectionState: varchar('connection_state', { length: 28 }).notNull().default('OFFLINE'),
    latestBalance: numeric('latest_balance', { precision: 18, scale: 2 }).notNull().default('0'),
    latestEquity: numeric('latest_equity', { precision: 18, scale: 2 }).notNull().default('0'),
    floatingPnl: numeric('floating_pnl', { precision: 18, scale: 2 }).notNull().default('0'),
    dailyDdPct: numeric('daily_dd_pct', { precision: 6, scale: 2 }).notNull().default('0'),
    overallDdPct: numeric('overall_dd_pct', { precision: 6, scale: 2 }).notNull().default('0'),
    openBotPositions: smallint('open_bot_positions').notNull().default(0),
    lastSyncedAt: timestamp('last_synced_at', { withTimezone: true }),
    unboundAt: timestamp('unbound_at', { withTimezone: true }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_mt5_accounts_id_user').on(t.id, t.userId),
    uniqueIndex('uq_mt5_accounts_active_login_server')
      .on(t.mt5Login, t.brokerServer)
      .where(sql`${t.status} = 'ACTIVE'`),
    foreignKey({
      name: 'fk_mt5_accounts_agent_tenant',
      columns: [t.agentId, t.userId],
      foreignColumns: [agents.id, agents.userId],
    }),
    foreignKey({
      name: 'fk_mt5_accounts_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }),
    foreignKey({
      name: 'fk_mt5_accounts_license_tenant',
      columns: [t.licenseId, t.userId],
      foreignColumns: [licenses.id, licenses.userId],
    }),
    index('idx_mt5_accounts_user_status').on(t.userId, t.status),
  ],
);

export const tradingConfigurations = pgTable(
  'trading_configurations',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    mt5AccountId: uuid('mt5_account_id').notNull().unique(),
    configVersion: integer('config_version').notNull().default(1),
    autoTradeEnabled: boolean('auto_trade_enabled').notNull().default(false),
    strategyMethod: varchar('strategy_method', { length: 64 })
      .notNull()
      .default('AI_SUPER_SYNTHESIS'),
    entryTimeframe: varchar('entry_timeframe', { length: 16 }).notNull().default('M15'),
    symbols: jsonb('symbols').$type<string[]>().notNull().default([]),
    riskPerTradePct: numeric('risk_per_trade_pct', { precision: 5, scale: 2 })
      .notNull()
      .default('1.00'),
    maxLotCap: numeric('max_lot_cap', { precision: 8, scale: 2 }).notNull().default('1.00'),
    maxOpenTrades: smallint('max_open_trades').notNull().default(2),
    maxDailyDdPct: numeric('max_daily_dd_pct', { precision: 5, scale: 2 })
      .notNull()
      .default('5.00'),
    maxTotalDdPct: numeric('max_total_dd_pct', { precision: 5, scale: 2 })
      .notNull()
      .default('10.00'),
    killSwitchScope: varchar('kill_switch_scope', { length: 32 })
      .notNull()
      .default('BOT_POSITIONS_ONLY'),
    killSwitchLatched: boolean('kill_switch_latched').notNull().default(false),
    parametersJson: jsonb('parameters_json')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_trading_configs_mt5_tenant',
      columns: [t.mt5AccountId, t.userId],
      foreignColumns: [mt5Accounts.id, mt5Accounts.userId],
    }).onDelete('cascade'),
  ],
);

export const agentHeartbeats = pgTable(
  'agent_heartbeats',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    agentId: uuid('agent_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    deviceId: uuid('device_id').notNull(),
    mt5AccountId: uuid('mt5_account_id'),
    agentVersion: varchar('agent_version', { length: 32 }).notNull(),
    engineState: varchar('engine_state', { length: 32 }).notNull(),
    terminalRunning: boolean('terminal_running').notNull(),
    brokerConnected: boolean('broker_connected').notNull(),
    equitySnapshot: numeric('equity_snapshot', { precision: 18, scale: 2 }),
    openPositionsCount: smallint('open_positions_count').notNull().default(0),
    latencyMs: integer('latency_ms'),
    ipAddress: varchar('ip_address', { length: 64 }),
    recordedAt: timestamp('recorded_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_agent_heartbeats_agent_tenant',
      columns: [t.agentId, t.userId],
      foreignColumns: [agents.id, agents.userId],
    }).onDelete('cascade'),
    foreignKey({
      name: 'fk_agent_heartbeats_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('cascade'),
    foreignKey({
      name: 'fk_agent_heartbeats_mt5_tenant',
      columns: [t.mt5AccountId, t.userId],
      foreignColumns: [mt5Accounts.id, mt5Accounts.userId],
    }),
    index('idx_agent_heartbeats_agent_time').on(t.agentId, t.recordedAt),
  ],
);

export const agentEvents = pgTable(
  'agent_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    agentId: uuid('agent_id').notNull(),
    mt5AccountId: uuid('mt5_account_id'),
    eventUuid: uuid('event_uuid').notNull().unique(),
    eventType: varchar('event_type', { length: 48 }).notNull(),
    severity: varchar('severity', { length: 16 }).notNull().default('INFO'),
    clientOrderId: varchar('client_order_id', { length: 32 }),
    mt5Ticket: bigint('mt5_ticket', { mode: 'bigint' }),
    mt5Retcode: integer('mt5_retcode'),
    summary: varchar('summary', { length: 255 }).notNull(),
    payload: jsonb('payload').$type<Record<string, unknown>>().notNull().default({}),
    occurredAt: timestamp('occurred_at', { withTimezone: true }).notNull(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_agent_events_agent_tenant',
      columns: [t.agentId, t.userId],
      foreignColumns: [agents.id, agents.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_agent_events_mt5_tenant',
      columns: [t.mt5AccountId, t.userId],
      foreignColumns: [mt5Accounts.id, mt5Accounts.userId],
    }),
    index('idx_agent_events_user_occurred').on(t.userId, t.occurredAt),
  ],
);
