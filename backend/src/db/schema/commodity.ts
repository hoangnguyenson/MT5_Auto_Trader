import { sql } from 'drizzle-orm';
import {
  bigint,
  boolean,
  char,
  date,
  foreignKey,
  index,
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
import { users } from './identity.ts';
import { devices, licenseActivations } from './licensing.ts';
import { uuidv7 } from './utils.ts';

export const CANONICAL_30_COMMODITY_TABLES = [
  // Global Catalog, Tier Policy, Market Data, AI & Release Tables (10)
  'commodity_brokers',
  'commodity_instruments',
  'commodity_contract_specs',
  'commodity_trading_sessions',
  'commodity_capital_tier_policies',
  'commodity_market_bars',
  'commodity_market_events',
  'commodity_ai_models',
  'commodity_model_evaluations',
  'commodity_agent_releases',
  // Tenant-Isolated Agent, Account, Risk, Advisory, Strategy & Execution Tables (20)
  'commodity_agents',
  'commodity_agent_heartbeats',
  'commodity_broker_connections',
  'commodity_accounts',
  'commodity_account_snapshots',
  'commodity_advisory_profiles',
  'commodity_risk_profiles',
  'commodity_risk_snapshots',
  'commodity_strategies',
  'commodity_strategy_versions',
  'commodity_signals',
  'commodity_orders',
  'commodity_fills',
  'commodity_positions',
  'commodity_execution_events',
  'commodity_idempotency_keys',
  'commodity_execution_jobs',
  'commodity_execution_job_events',
  'commodity_backtest_runs',
  'commodity_ai_predictions',
] as const;

// ----------------------------------------------------------------------------
// 1. GLOBAL CATALOG & GOVERNED AI / RELEASE TABLES (10)
// ----------------------------------------------------------------------------

export const commodityBrokers = pgTable('commodity_brokers', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  providerCode: varchar('provider_code', { length: 32 }).notNull().unique(),
  name: varchar('name', { length: 120 }).notNull(),
  connectorType: varchar('connector_type', { length: 32 }).notNull(),
  capabilitiesJson: jsonb('capabilities_json').$type<Record<string, unknown>>().notNull().default({}),
  status: varchar('status', { length: 24 }).notNull().default('PAPER_ONLY'),
  configVersion: integer('config_version').notNull().default(1),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityInstruments = pgTable(
  'commodity_instruments',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    brokerId: uuid('broker_id')
      .notNull()
      .references(() => commodityBrokers.id, { onDelete: 'restrict' }),
    providerInstrumentId: varchar('provider_instrument_id', { length: 64 }).notNull(),
    symbol: varchar('symbol', { length: 32 }).notNull(),
    contractMonthCode: varchar('contract_month_code', { length: 32 }).notNull(),
    name: varchar('name', { length: 120 }).notNull(),
    exchange: varchar('exchange', { length: 24 }).notNull(),
    category: varchar('category', { length: 32 }).notNull(),
    productGroup: varchar('product_group', { length: 32 }).notNull(),
    settlementType: varchar('settlement_type', { length: 24 }).notNull().default('CASH'),
    status: varchar('status', { length: 24 }).notNull().default('ACTIVE'),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_instruments_broker_provider_id').on(
      t.brokerId,
      t.providerInstrumentId,
    ),
    index('idx_commodity_instruments_group_status').on(t.productGroup, t.status),
  ],
);

export const commodityContractSpecs = pgTable(
  'commodity_contract_specs',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    instrumentId: uuid('instrument_id')
      .notNull()
      .references(() => commodityInstruments.id, { onDelete: 'cascade' }),
    version: integer('version').notNull().default(1),
    expiry: date('expiry'),
    firstNoticeDate: date('first_notice_date'),
    mandatoryCloseAt: timestamp('mandatory_close_at', { withTimezone: true }),
    tickSize: numeric('tick_size', { precision: 18, scale: 6 }).notNull(),
    tickValue: numeric('tick_value', { precision: 18, scale: 4 }).notNull(),
    contractSize: numeric('contract_size', { precision: 18, scale: 4 }).notNull(),
    unitLabel: varchar('unit_label', { length: 32 }).notNull(),
    currency: char('currency', { length: 3 }).notNull().default('USD'),
    initialMarginExchange: numeric('initial_margin_exchange', { precision: 18, scale: 2 }).notNull(),
    mxvMarginMultiplier: numeric('mxv_margin_multiplier', { precision: 6, scale: 4 })
      .notNull()
      .default('1.2000'),
    effectiveInitialMarginVnd: numeric('effective_initial_margin_vnd', {
      precision: 18,
      scale: 0,
    }).notNull(),
    maintenanceMarginVnd: numeric('maintenance_margin_vnd', { precision: 18, scale: 0 }).notNull(),
    feePerLotVnd: numeric('fee_per_lot_vnd', { precision: 18, scale: 0 }).notNull().default('0'),
    sourceDocRef: varchar('source_doc_ref', { length: 255 }),
    isCurrent: boolean('is_current').notNull().default(true),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_contract_specs_ver').on(t.instrumentId, t.version),
    uniqueIndex('uq_commodity_contract_specs_current')
      .on(t.instrumentId)
      .where(sql`${t.isCurrent} = TRUE`),
  ],
);

export const commodityTradingSessions = pgTable('commodity_trading_sessions', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  instrumentId: uuid('instrument_id')
    .notNull()
    .references(() => commodityInstruments.id, { onDelete: 'cascade' }),
  timezone: varchar('timezone', { length: 64 }).notNull(),
  sessionDefinition: jsonb('session_definition').$type<Record<string, unknown>>().notNull(),
  holidaysJson: jsonb('holidays_json').$type<string[]>().notNull().default([]),
  effectiveFrom: date('effective_from').notNull(),
  effectiveTo: date('effective_to'),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityCapitalTierPolicies = pgTable('commodity_capital_tier_policies', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  tierCode: varchar('tier_code', { length: 36 }).notNull().unique(),
  displayName: varchar('display_name', { length: 120 }).notNull(),
  policyVersion: integer('policy_version').notNull().default(1),
  minEquityVnd: numeric('min_equity_vnd', { precision: 18, scale: 0 }).notNull(),
  maxEquityVnd: numeric('max_equity_vnd', { precision: 18, scale: 0 }),
  hysteresisBufferVnd: numeric('hysteresis_buffer_vnd', { precision: 18, scale: 0 })
    .notNull()
    .default('10000000'),
  allowedProductGroups: jsonb('allowed_product_groups').$type<string[]>().notNull(),
  maxMarginUtilizationPct: numeric('max_margin_utilization_pct', { precision: 5, scale: 2 }).notNull(),
  maxSingleContractMarginPct: numeric('max_single_contract_margin_pct', {
    precision: 5,
    scale: 2,
  }).notNull(),
  enableDynamicNanoDownshift: boolean('enable_dynamic_nano_downshift').notNull().default(true),
  requiresAdvisorApproval: boolean('requires_advisor_approval').notNull().default(false),
  isActive: boolean('is_active').notNull().default(true),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityMarketBars = pgTable(
  'commodity_market_bars',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    instrumentId: uuid('instrument_id')
      .notNull()
      .references(() => commodityInstruments.id, { onDelete: 'cascade' }),
    ownerUserId: uuid('owner_user_id').references(() => users.id, { onDelete: 'cascade' }),
    redistributionScope: varchar('redistribution_scope', { length: 32 })
      .notNull()
      .default('TENANT_PRIVATE'),
    timeframe: varchar('timeframe', { length: 12 }).notNull(),
    startTimeUtc: timestamp('start_time_utc', { withTimezone: true }).notNull(),
    endTimeUtc: timestamp('end_time_utc', { withTimezone: true }).notNull(),
    open: numeric('open', { precision: 18, scale: 6 }).notNull(),
    high: numeric('high', { precision: 18, scale: 6 }).notNull(),
    low: numeric('low', { precision: 18, scale: 6 }).notNull(),
    close: numeric('close', { precision: 18, scale: 6 }).notNull(),
    volume: numeric('volume', { precision: 18, scale: 4 }).notNull().default('0'),
    source: varchar('source', { length: 48 }).notNull(),
    qualityStatus: varchar('quality_status', { length: 24 }).notNull().default('OK'),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    index('idx_commodity_market_bars_lookup').on(t.instrumentId, t.timeframe, t.startTimeUtc),
  ],
);

export const commodityMarketEvents = pgTable('commodity_market_events', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  instrumentId: uuid('instrument_id').references(() => commodityInstruments.id, {
    onDelete: 'cascade',
  }),
  eventType: varchar('event_type', { length: 48 }).notNull(),
  eventTime: timestamp('event_time', { withTimezone: true }).notNull(),
  source: varchar('source', { length: 64 }).notNull(),
  payloadRef: jsonb('payload_ref').$type<Record<string, unknown>>().notNull().default({}),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityAiModels = pgTable(
  'commodity_ai_models',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    modelName: varchar('model_name', { length: 96 }).notNull(),
    version: varchar('version', { length: 32 }).notNull(),
    modelScope: varchar('model_scope', { length: 32 }).notNull().default('REGIME_DETECTION'),
    artifactRef: varchar('artifact_ref', { length: 255 }).notNull(),
    artifactSha256: char('artifact_sha256', { length: 64 }).notNull(),
    datasetLineageJson: jsonb('dataset_lineage_json')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    status: varchar('status', { length: 24 }).notNull().default('PAPER_ONLY'),
    evaluationStatus: varchar('evaluation_status', { length: 24 }).notNull().default('EVALUATED'),
    approvedByUserId: uuid('approved_by_user_id').references(() => users.id, {
      onDelete: 'set null',
    }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [uniqueIndex('uq_commodity_ai_models_name_ver').on(t.modelName, t.version)],
);

export const commodityModelEvaluations = pgTable('commodity_model_evaluations', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  modelId: uuid('model_id')
    .notNull()
    .references(() => commodityAiModels.id, { onDelete: 'cascade' }),
  datasetId: varchar('dataset_id', { length: 96 }).notNull(),
  metrics: jsonb('metrics').$type<Record<string, unknown>>().notNull(),
  evaluationDate: timestamp('evaluation_date', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityAgentReleases = pgTable('commodity_agent_releases', {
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

// ----------------------------------------------------------------------------
// 2. TENANT-SCOPED AGENT, ACCOUNT, RISK, ADVISORY & EXECUTION TABLES (20)
// ----------------------------------------------------------------------------

export const commodityAgents = pgTable(
  'commodity_agents',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    deviceId: uuid('device_id').notNull(),
    licenseActivationId: uuid('license_activation_id'),
    agentInstanceKey: varchar('agent_instance_key', { length: 64 })
      .notNull()
      .default('commodity_primary'),
    agentVersion: varchar('agent_version', { length: 32 }).notNull(),
    connectorCode: varchar('connector_code', { length: 32 }).notNull().default('PAPER_SIM'),
    paperModeOnly: boolean('paper_mode_only').notNull().default(true),
    status: varchar('status', { length: 24 }).notNull().default('OFFLINE'),
    brokerConnected: boolean('broker_connected').notNull().default(false),
    lastHeartbeatAt: timestamp('last_heartbeat_at', { withTimezone: true }),
    connectionMetadata: jsonb('connection_metadata')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_agents_id_user').on(t.id, t.userId),
    uniqueIndex('uq_commodity_agents_device_instance').on(t.deviceId, t.agentInstanceKey),
    foreignKey({
      name: 'fk_commodity_agents_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_commodity_agents_activation_tenant',
      columns: [t.licenseActivationId, t.userId],
      foreignColumns: [licenseActivations.id, licenseActivations.userId],
    }),
  ],
);

export const commodityBrokerConnections = pgTable(
  'commodity_broker_connections',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    brokerId: uuid('broker_id')
      .notNull()
      .references(() => commodityBrokers.id, { onDelete: 'restrict' }),
    authMode: varchar('auth_mode', { length: 32 }).notNull().default('LOCAL_DPAPI_VAULT'),
    status: varchar('status', { length: 24 }).notNull().default('PENDING_AGENT_SYNC'),
    memberCode: varchar('member_code', { length: 32 }),
    externalRef: varchar('external_ref', { length: 128 }),
    localVaultSecretRef: varchar('local_vault_secret_ref', { length: 128 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [uniqueIndex('uq_commodity_broker_conn_id_user').on(t.id, t.userId)],
);

export const commodityAccounts = pgTable(
  'commodity_accounts',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    connectionId: uuid('connection_id').notNull(),
    commodityAgentId: uuid('commodity_agent_id'),
    externalAccountId: varchar('external_account_id', { length: 64 }).notNull(),
    accountMode: varchar('account_mode', { length: 16 }).notNull().default('PAPER'),
    currency: char('currency', { length: 3 }).notNull().default('VND'),
    fxRateUsdVnd: numeric('fx_rate_usd_vnd', { precision: 12, scale: 2 })
      .notNull()
      .default('25850.00'),
    latestBalance: numeric('latest_balance', { precision: 18, scale: 2 }).notNull().default('0'),
    latestEquity: numeric('latest_equity', { precision: 18, scale: 2 }).notNull().default('0'),
    latestEquityVnd: numeric('latest_equity_vnd', { precision: 18, scale: 0 }).notNull().default('0'),
    marginUsed: numeric('margin_used', { precision: 18, scale: 2 }).notNull().default('0'),
    marginAvailable: numeric('margin_available', { precision: 18, scale: 2 }).notNull().default('0'),
    assignedCapitalTier: varchar('assigned_capital_tier', { length: 36 })
      .notNull()
      .default('TIER_1_NANO_UNDER_200M'),
    autoTradeEnabled: boolean('auto_trade_enabled').notNull().default(false),
    liveApprovedAt: timestamp('live_approved_at', { withTimezone: true }),
    status: varchar('status', { length: 24 }).notNull().default('ACTIVE'),
    lastSyncedAt: timestamp('last_synced_at', { withTimezone: true }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_accounts_id_user').on(t.id, t.userId),
    uniqueIndex('uq_commodity_accounts_conn_ext').on(t.connectionId, t.externalAccountId),
    foreignKey({
      name: 'fk_commodity_accounts_conn_tenant',
      columns: [t.connectionId, t.userId],
      foreignColumns: [commodityBrokerConnections.id, commodityBrokerConnections.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_commodity_accounts_agent_tenant',
      columns: [t.commodityAgentId, t.userId],
      foreignColumns: [commodityAgents.id, commodityAgents.userId],
    }),
  ],
);

export const commodityAgentHeartbeats = pgTable(
  'commodity_agent_heartbeats',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    commodityAgentId: uuid('commodity_agent_id').notNull(),
    accountId: uuid('account_id'),
    engineState: varchar('engine_state', { length: 32 }).notNull(),
    brokerConnected: boolean('broker_connected').notNull(),
    feedLatencyMs: integer('feed_latency_ms'),
    orderLatencyMs: integer('order_latency_ms'),
    reconciliationDriftCount: smallint('reconciliation_drift_count').notNull().default(0),
    equityVndSnapshot: numeric('equity_vnd_snapshot', { precision: 18, scale: 0 }),
    recordedAt: timestamp('recorded_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_commodity_hb_agent_tenant',
      columns: [t.commodityAgentId, t.userId],
      foreignColumns: [commodityAgents.id, commodityAgents.userId],
    }).onDelete('cascade'),
    foreignKey({
      name: 'fk_commodity_hb_account_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }),
    index('idx_commodity_hb_agent_time').on(t.commodityAgentId, t.recordedAt),
  ],
);

export const commodityAccountSnapshots = pgTable(
  'commodity_account_snapshots',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    accountId: uuid('account_id').notNull(),
    balance: numeric('balance', { precision: 18, scale: 2 }).notNull(),
    equity: numeric('equity', { precision: 18, scale: 2 }).notNull(),
    equityVnd: numeric('equity_vnd', { precision: 18, scale: 0 }).notNull(),
    marginUsed: numeric('margin_used', { precision: 18, scale: 2 }).notNull(),
    marginAvailable: numeric('margin_available', { precision: 18, scale: 2 }).notNull(),
    capturedAt: timestamp('captured_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_commodity_acc_snap_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('cascade'),
    index('idx_commodity_acc_snap_time').on(t.accountId, t.capturedAt),
  ],
);

export const commodityAdvisoryProfiles = pgTable(
  'commodity_advisory_profiles',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    accountId: uuid('account_id').notNull(),
    advisorUserId: uuid('advisor_user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    profileVersion: integer('profile_version').notNull().default(1),
    approvedSymbolsJson: jsonb('approved_symbols_json').$type<string[]>().notNull(),
    maxLotsPerSymbolJson: jsonb('max_lots_per_symbol_json')
      .$type<Record<string, number>>()
      .notNull(),
    customLimitsJson: jsonb('custom_limits_json')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    advisorNotes: text('advisor_notes').notNull(),
    checksumSha256: char('checksum_sha256', { length: 64 }).notNull(),
    status: varchar('status', { length: 24 }).notNull().default('AWAITING_CUSTOMER_CONFIRMATION'),
    customerConfirmedAt: timestamp('customer_confirmed_at', { withTimezone: true }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_advisory_acc_ver').on(t.accountId, t.profileVersion),
    foreignKey({
      name: 'fk_commodity_advisory_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('cascade'),
  ],
);

export const commodityRiskProfiles = pgTable(
  'commodity_risk_profiles',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    accountId: uuid('account_id').notNull().unique(),
    version: integer('version').notNull().default(1),
    riskPerTradePct: numeric('risk_per_trade_pct', { precision: 5, scale: 2 })
      .notNull()
      .default('0.50'),
    dailyLossLimitPct: numeric('daily_loss_limit_pct', { precision: 5, scale: 2 })
      .notNull()
      .default('2.00'),
    maxDrawdownPct: numeric('max_drawdown_pct', { precision: 5, scale: 2 })
      .notNull()
      .default('5.00'),
    maxSimultaneousPositions: smallint('max_simultaneous_positions').notNull().default(3),
    maxExposurePerInstrumentPct: numeric('max_exposure_per_instrument_pct', {
      precision: 5,
      scale: 2,
    })
      .notNull()
      .default('30.00'),
    maxConcurrentOrders: smallint('max_concurrent_orders').notNull().default(5),
    maxPriceDeviationTicks: integer('max_price_deviation_ticks').notNull().default(20),
    maxQuoteAgeMs: integer('max_quote_age_ms').notNull().default(5000),
    preFndCutoffHours: integer('pre_fnd_cutoff_hours').notNull().default(24),
    dynamicNanoDownshiftEnabled: boolean('dynamic_nano_downshift_enabled').notNull().default(true),
    killSwitchLatched: boolean('kill_switch_latched').notNull().default(false),
    limitsJson: jsonb('limits_json').$type<Record<string, unknown>>().notNull().default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_commodity_risk_profile_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('cascade'),
  ],
);

export const commodityRiskSnapshots = pgTable(
  'commodity_risk_snapshots',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    accountId: uuid('account_id').notNull(),
    exposureVnd: numeric('exposure_vnd', { precision: 18, scale: 0 }).notNull(),
    marginRatio: numeric('margin_ratio', { precision: 6, scale: 2 }).notNull(),
    drawdown: numeric('drawdown', { precision: 6, scale: 2 }).notNull(),
    activeCapitalTier: varchar('active_capital_tier', { length: 36 }).notNull(),
    capturedAt: timestamp('captured_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_commodity_risk_snap_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('cascade'),
    index('idx_commodity_risk_snap_time').on(t.accountId, t.capturedAt),
  ],
);

export const commodityStrategies = pgTable('commodity_strategies', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  ownerId: uuid('owner_id').references(() => users.id, { onDelete: 'cascade' }),
  code: varchar('code', { length: 64 }).notNull().unique(),
  name: varchar('name', { length: 120 }).notNull(),
  targetProductGroup: varchar('target_product_group', { length: 32 })
    .notNull()
    .default('SILVER_NANO'),
  status: varchar('status', { length: 24 }).notNull().default('ACTIVE'),
  domain: varchar('domain', { length: 24 }).notNull().default('COMMODITY'),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityStrategyVersions = pgTable(
  'commodity_strategy_versions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    strategyId: uuid('strategy_id')
      .notNull()
      .references(() => commodityStrategies.id, { onDelete: 'cascade' }),
    version: integer('version').notNull().default(1),
    configJson: jsonb('config_json').$type<Record<string, unknown>>().notNull(),
    checksum: char('checksum', { length: 64 }).notNull(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [uniqueIndex('uq_commodity_strategy_ver').on(t.strategyId, t.version)],
);

export const commoditySignals = pgTable(
  'commodity_signals',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    accountId: uuid('account_id').notNull(),
    strategyVersionId: uuid('strategy_version_id')
      .notNull()
      .references(() => commodityStrategyVersions.id, { onDelete: 'restrict' }),
    instrumentId: uuid('instrument_id')
      .notNull()
      .references(() => commodityInstruments.id, { onDelete: 'restrict' }),
    direction: varchar('direction', { length: 8 }).notNull(),
    confidence: numeric('confidence', { precision: 5, scale: 4 }).notNull(),
    regimeLabel: varchar('regime_label', { length: 32 }),
    downshiftedToNano: boolean('downshifted_to_nano').notNull().default(false),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_commodity_signals_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('cascade'),
  ],
);

export const commodityOrders = pgTable(
  'commodity_orders',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    brokerId: uuid('broker_id')
      .notNull()
      .references(() => commodityBrokers.id, { onDelete: 'restrict' }),
    accountId: uuid('account_id').notNull(),
    instrumentId: uuid('instrument_id')
      .notNull()
      .references(() => commodityInstruments.id, { onDelete: 'restrict' }),
    clientOrderId: varchar('client_order_id', { length: 64 }).notNull(),
    externalOrderId: varchar('external_order_id', { length: 96 }),
    side: varchar('side', { length: 8 }).notNull(),
    type: varchar('type', { length: 20 }).notNull(),
    timeInForce: varchar('time_in_force', { length: 12 }).notNull().default('DAY'),
    qty: integer('qty').notNull(),
    filledQty: integer('filled_qty').notNull().default(0),
    price: numeric('price', { precision: 18, scale: 6 }),
    stopPrice: numeric('stop_price', { precision: 18, scale: 6 }),
    status: varchar('status', { length: 24 }).notNull().default('CREATED'),
    reconciliationRequired: boolean('reconciliation_required').notNull().default(false),
    rejectReason: varchar('reject_reason', { length: 255 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_orders_id_user').on(t.id, t.userId),
    uniqueIndex('uq_commodity_orders_client_id').on(t.accountId, t.clientOrderId),
    uniqueIndex('uq_commodity_orders_external_id')
      .on(t.brokerId, t.accountId, t.externalOrderId)
      .where(sql`${t.externalOrderId} IS NOT NULL`),
    foreignKey({
      name: 'fk_commodity_orders_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('restrict'),
    index('idx_commodity_orders_acc_status_created').on(t.accountId, t.status, t.createdAt),
  ],
);

export const commodityFills = pgTable(
  'commodity_fills',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    accountId: uuid('account_id').notNull(),
    orderId: uuid('order_id').notNull(),
    externalExecutionId: varchar('external_execution_id', { length: 96 }).notNull(),
    qty: integer('qty').notNull(),
    price: numeric('price', { precision: 18, scale: 6 }).notNull(),
    fee: numeric('fee', { precision: 18, scale: 4 }).notNull().default('0'),
    feeCurrency: char('fee_currency', { length: 3 }).notNull().default('VND'),
    executedAt: timestamp('executed_at', { withTimezone: true }).notNull(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_fills_ext_exec').on(t.accountId, t.externalExecutionId),
    foreignKey({
      name: 'fk_commodity_fills_order_tenant',
      columns: [t.orderId, t.userId],
      foreignColumns: [commodityOrders.id, commodityOrders.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_commodity_fills_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('restrict'),
    index('idx_commodity_fills_order_exec').on(t.orderId, t.executedAt),
  ],
);

export const commodityPositions = pgTable(
  'commodity_positions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    accountId: uuid('account_id').notNull(),
    instrumentId: uuid('instrument_id')
      .notNull()
      .references(() => commodityInstruments.id, { onDelete: 'restrict' }),
    side: varchar('side', { length: 8 }).notNull(),
    qty: integer('qty').notNull(),
    avgPrice: numeric('avg_price', { precision: 18, scale: 6 }).notNull(),
    unrealizedPnlVnd: numeric('unrealized_pnl_vnd', { precision: 18, scale: 0 })
      .notNull()
      .default('0'),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_positions_acc_inst_side').on(t.accountId, t.instrumentId, t.side),
    foreignKey({
      name: 'fk_commodity_positions_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('restrict'),
  ],
);

export const commodityExecutionEvents = pgTable(
  'commodity_execution_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    accountId: uuid('account_id').notNull(),
    orderId: uuid('order_id'),
    eventUuid: uuid('event_uuid').notNull().unique(),
    eventType: varchar('event_type', { length: 48 }).notNull(),
    brokerEventId: varchar('broker_event_id', { length: 96 }),
    payloadRedacted: jsonb('payload_redacted')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_commodity_exec_events_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_commodity_exec_events_ord_tenant',
      columns: [t.orderId, t.userId],
      foreignColumns: [commodityOrders.id, commodityOrders.userId],
    }),
  ],
);

export const commodityIdempotencyKeys = pgTable(
  'commodity_idempotency_keys',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'cascade' }),
    accountId: uuid('account_id').notNull(),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull(),
    requestHash: char('request_hash', { length: 64 }).notNull(),
    resultRef: varchar('result_ref', { length: 128 }),
    status: varchar('status', { length: 24 }).notNull().default('COMPLETED'),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_commodity_idempotency_acc_key').on(t.accountId, t.idempotencyKey),
    foreignKey({
      name: 'fk_commodity_idem_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('cascade'),
  ],
);

export const commodityExecutionJobs = pgTable(
  'commodity_execution_jobs',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    commodityAgentId: uuid('commodity_agent_id').notNull(),
    deviceId: uuid('device_id').notNull(),
    accountId: uuid('account_id').notNull(),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull(),
    jobType: varchar('job_type', { length: 48 }).notNull(),
    policyVersion: integer('policy_version').notNull().default(1),
    payload: jsonb('payload').$type<Record<string, unknown>>().notNull().default({}),
    status: varchar('status', { length: 24 }).notNull().default('CREATED'),
    attemptCount: smallint('attempt_count').notNull().default(0),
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
    uniqueIndex('uq_commodity_jobs_id_user').on(t.id, t.userId),
    uniqueIndex('uq_commodity_jobs_user_idempotency').on(t.userId, t.idempotencyKey),
    foreignKey({
      name: 'fk_commodity_jobs_agent_tenant',
      columns: [t.commodityAgentId, t.userId],
      foreignColumns: [commodityAgents.id, commodityAgents.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_commodity_jobs_device_tenant',
      columns: [t.deviceId, t.userId],
      foreignColumns: [devices.id, devices.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_commodity_jobs_acc_tenant',
      columns: [t.accountId, t.userId],
      foreignColumns: [commodityAccounts.id, commodityAccounts.userId],
    }).onDelete('restrict'),
    index('idx_commodity_jobs_agent_status').on(t.commodityAgentId, t.status, t.createdAt),
  ],
);

export const commodityExecutionJobEvents = pgTable(
  'commodity_execution_job_events',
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
      name: 'fk_commodity_job_events_tenant',
      columns: [t.jobId, t.userId],
      foreignColumns: [commodityExecutionJobs.id, commodityExecutionJobs.userId],
    }).onDelete('restrict'),
  ],
);

export const commodityBacktestRuns = pgTable('commodity_backtest_runs', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  userId: uuid('user_id')
    .notNull()
    .references(() => users.id, { onDelete: 'cascade' }),
  strategyVersionId: uuid('strategy_version_id')
    .notNull()
    .references(() => commodityStrategyVersions.id, { onDelete: 'restrict' }),
  instrumentId: uuid('instrument_id')
    .notNull()
    .references(() => commodityInstruments.id, { onDelete: 'restrict' }),
  datasetId: varchar('dataset_id', { length: 96 }).notNull(),
  period: varchar('period', { length: 64 }).notNull(),
  config: jsonb('config').$type<Record<string, unknown>>().notNull(),
  assumptionsJson: jsonb('assumptions_json').$type<Record<string, unknown>>().notNull(),
  metrics: jsonb('metrics').$type<Record<string, unknown>>().notNull(),
  status: varchar('status', { length: 24 }).notNull().default('COMPLETED'),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
});

export const commodityAiPredictions = pgTable('commodity_ai_predictions', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  userId: uuid('user_id')
    .notNull()
    .references(() => users.id, { onDelete: 'cascade' }),
  modelId: uuid('model_id')
    .notNull()
    .references(() => commodityAiModels.id, { onDelete: 'restrict' }),
  instrumentId: uuid('instrument_id')
    .notNull()
    .references(() => commodityInstruments.id, { onDelete: 'restrict' }),
  prediction: jsonb('prediction').$type<Record<string, unknown>>().notNull(),
  featuresRef: varchar('features_ref', { length: 160 }),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
});
