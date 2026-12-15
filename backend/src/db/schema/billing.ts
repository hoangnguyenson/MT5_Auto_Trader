import { sql } from 'drizzle-orm';
import {
  bigint,
  boolean,
  char,
  foreignKey,
  index,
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
import { uuidv7 } from './utils.ts';

export const paymentProviders = pgTable('payment_providers', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  code: varchar('code', { length: 32 }).notNull().unique(),
  displayName: varchar('display_name', { length: 96 }).notNull(),
  supportedCurrencies: jsonb('supported_currencies').$type<string[]>().notNull(),
  supportsFixedDuration: boolean('supports_fixed_duration').notNull(),
  supportsNativeRecurring: boolean('supports_native_recurring').notNull(),
  supportsOffSessionCharge: boolean('supports_off_session_charge').notNull(),
  supportsProgrammaticRefund: boolean('supports_programmatic_refund').notNull(),
  supportsPartialRefund: boolean('supports_partial_refund').notNull(),
  isEnabled: boolean('is_enabled').notNull().default(true),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const plans = pgTable('plans', {
  id: uuid('id').primaryKey().$defaultFn(uuidv7),
  code: varchar('code', { length: 32 }).notNull().unique(),
  name: varchar('name', { length: 120 }).notNull(),
  description: text('description').notNull(),
  tierRank: smallint('tier_rank').notNull(),
  tierValueWeight: smallint('tier_value_weight').notNull(),
  isTrialEligible: boolean('is_trial_eligible').notNull().default(false),
  trialDays: smallint('trial_days').notNull().default(0),
  gracePeriodDays: smallint('grace_period_days').notNull().default(5),
  status: varchar('status', { length: 20 }).notNull().default('ACTIVE'),
  createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
});

export const planPrices = pgTable(
  'plan_prices',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    planId: uuid('plan_id')
      .notNull()
      .references(() => plans.id, { onDelete: 'restrict' }),
    skuCode: varchar('sku_code', { length: 32 }).notNull().unique(),
    currency: char('currency', { length: 3 }).notNull(),
    billingModel: varchar('billing_model', { length: 24 }).notNull(),
    intervalMonths: smallint('interval_months').notNull(),
    durationDays: smallint('duration_days').notNull(),
    bonusDays: smallint('bonus_days').notNull().default(0),
    amountMinor: bigint('amount_minor', { mode: 'bigint' }).notNull(),
    providerPriceMetadata: jsonb('provider_price_metadata')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    isActive: boolean('is_active').notNull().default(true),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_plan_prices_active_matrix')
      .on(t.planId, t.currency, t.billingModel, t.intervalMonths)
      .where(sql`${t.isActive} = TRUE`),
  ],
);

export const subscriptions = pgTable(
  'subscriptions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    planId: uuid('plan_id')
      .notNull()
      .references(() => plans.id, { onDelete: 'restrict' }),
    planPriceId: uuid('plan_price_id').references(() => planPrices.id, { onDelete: 'restrict' }),
    billingModel: varchar('billing_model', { length: 24 }).notNull(),
    status: varchar('status', { length: 24 }).notNull().default('PENDING'),
    currency: char('currency', { length: 3 }).notNull(),
    paymentProviderId: uuid('payment_provider_id').references(() => paymentProviders.id, {
      onDelete: 'restrict',
    }),
    providerSubscriptionRef: varchar('provider_subscription_ref', { length: 160 }),
    autoRenewAuthorized: boolean('auto_renew_authorized').notNull().default(false),
    recurringConsentAt: timestamp('recurring_consent_at', { withTimezone: true }),
    currentPeriodStart: timestamp('current_period_start', { withTimezone: true }).notNull(),
    currentPeriodEnd: timestamp('current_period_end', { withTimezone: true }).notNull(),
    gracePeriodEndsAt: timestamp('grace_period_ends_at', { withTimezone: true }),
    cancelAtPeriodEnd: boolean('cancel_at_period_end').notNull().default(false),
    cancelledAt: timestamp('cancelled_at', { withTimezone: true }),
    expiredAt: timestamp('expired_at', { withTimezone: true }),
    supersededBySubscriptionId: uuid('superseded_by_subscription_id'),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_subscriptions_id_user').on(t.id, t.userId),
    uniqueIndex('uq_subscriptions_one_live_per_user')
      .on(t.userId)
      .where(sql`${t.status} IN ('ACTIVE', 'PAST_DUE')`),
    uniqueIndex('uq_subscriptions_provider_ref')
      .on(t.paymentProviderId, t.providerSubscriptionRef)
      .where(sql`${t.providerSubscriptionRef} IS NOT NULL`),
    foreignKey({
      name: 'fk_subscriptions_superseded_by',
      columns: [t.supersededBySubscriptionId, t.userId],
      foreignColumns: [t.id, t.userId],
    }).onDelete('restrict'),
    index('idx_subscriptions_user_status').on(t.userId, t.status),
    index('idx_subscriptions_period_end').on(t.status, t.currentPeriodEnd),
  ],
);

export const orders = pgTable(
  'orders',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    planId: uuid('plan_id')
      .notNull()
      .references(() => plans.id, { onDelete: 'restrict' }),
    planPriceId: uuid('plan_price_id')
      .notNull()
      .references(() => planPrices.id, { onDelete: 'restrict' }),
    subscriptionId: uuid('subscription_id'),
    paymentProviderId: uuid('payment_provider_id')
      .notNull()
      .references(() => paymentProviders.id, { onDelete: 'restrict' }),
    orderNumber: varchar('order_number', { length: 36 }).notNull().unique(),
    orderType: varchar('order_type', { length: 32 }).notNull().default('INITIAL_CHECKOUT'),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull(),
    billingModel: varchar('billing_model', { length: 24 }).notNull(),
    currency: char('currency', { length: 3 }).notNull(),
    subtotalMinor: bigint('subtotal_minor', { mode: 'bigint' }).notNull(),
    discountMinor: bigint('discount_minor', { mode: 'bigint' }).notNull().default(0n),
    taxMinor: bigint('tax_minor', { mode: 'bigint' }).notNull().default(0n),
    totalAmountMinor: bigint('total_amount_minor', { mode: 'bigint' }).notNull(),
    voucherCode: varchar('voucher_code', { length: 32 }),
    providerCheckoutRef: varchar('provider_checkout_ref', { length: 190 }),
    billingCountry: char('billing_country', { length: 2 }).notNull().default('VN'),
    status: varchar('status', { length: 24 }).notNull().default('PENDING'),
    expiresAt: timestamp('expires_at', { withTimezone: true }).notNull(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_orders_id_user').on(t.id, t.userId),
    uniqueIndex('uq_orders_user_idempotency').on(t.userId, t.idempotencyKey),
    foreignKey({
      name: 'fk_orders_subscription_tenant',
      columns: [t.subscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
    index('idx_orders_user_created').on(t.userId, t.createdAt),
    index('idx_orders_provider_checkout_ref').on(t.providerCheckoutRef),
  ],
);

export const paymentTransactions = pgTable(
  'payment_transactions',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    orderId: uuid('order_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    subscriptionId: uuid('subscription_id'),
    paymentProviderId: uuid('payment_provider_id')
      .notNull()
      .references(() => paymentProviders.id, { onDelete: 'restrict' }),
    providerCode: varchar('provider_code', { length: 32 }).notNull(),
    providerTransactionId: varchar('provider_transaction_id', { length: 190 }).notNull(),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull(),
    currency: char('currency', { length: 3 }).notNull(),
    amountMinor: bigint('amount_minor', { mode: 'bigint' }).notNull(),
    feeMinor: bigint('fee_minor', { mode: 'bigint' }),
    status: varchar('status', { length: 24 }).notNull().default('PENDING'),
    paymentMethodSummary: varchar('payment_method_summary', { length: 64 }),
    reportingUsdFxRate: numeric('reporting_usd_fx_rate', { precision: 14, scale: 6 }),
    reportingAmountUsdCents: bigint('reporting_amount_usd_cents', { mode: 'bigint' }),
    lastProviderEventAt: timestamp('last_provider_event_at', { withTimezone: true }),
    paidAt: timestamp('paid_at', { withTimezone: true }),
    failureCode: varchar('failure_code', { length: 64 }),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_payment_tx_id_user').on(t.id, t.userId),
    uniqueIndex('uq_payment_tx_provider_ref').on(t.providerCode, t.providerTransactionId),
    uniqueIndex('uq_payment_tx_user_idempotency').on(t.userId, t.idempotencyKey),
    foreignKey({
      name: 'fk_payment_tx_order_tenant',
      columns: [t.orderId, t.userId],
      foreignColumns: [orders.id, orders.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_payment_tx_subscription_tenant',
      columns: [t.subscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
    index('idx_payment_tx_user_created').on(t.userId, t.createdAt),
  ],
);

export const subscriptionEvents = pgTable(
  'subscription_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    subscriptionId: uuid('subscription_id').notNull(),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    triggeredByTransactionId: uuid('triggered_by_transaction_id'),
    eventType: varchar('event_type', { length: 48 }).notNull(),
    fromStatus: varchar('from_status', { length: 24 }),
    toStatus: varchar('to_status', { length: 24 }).notNull(),
    periodEndBefore: timestamp('period_end_before', { withTimezone: true }),
    periodEndAfter: timestamp('period_end_after', { withTimezone: true }).notNull(),
    metadata: jsonb('metadata').$type<Record<string, unknown>>().notNull().default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    foreignKey({
      name: 'fk_sub_events_subscription_tenant',
      columns: [t.subscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_sub_events_tx_tenant',
      columns: [t.triggeredByTransactionId, t.userId],
      foreignColumns: [paymentTransactions.id, paymentTransactions.userId],
    }).onDelete('restrict'),
    index('idx_sub_events_sub_created').on(t.subscriptionId, t.createdAt),
  ],
);

export const paymentWebhookEvents = pgTable(
  'payment_webhook_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    paymentProviderId: uuid('payment_provider_id')
      .notNull()
      .references(() => paymentProviders.id, { onDelete: 'restrict' }),
    providerCode: varchar('provider_code', { length: 32 }).notNull(),
    providerEventId: varchar('provider_event_id', { length: 190 }).notNull(),
    paymentTransactionId: uuid('payment_transaction_id').references(() => paymentTransactions.id, {
      onDelete: 'restrict',
    }),
    orderId: uuid('order_id').references(() => orders.id, { onDelete: 'restrict' }),
    eventType: varchar('event_type', { length: 96 }).notNull(),
    signatureVerified: boolean('signature_verified').notNull(),
    processingStatus: varchar('processing_status', { length: 32 }).notNull().default('PROCESSING'),
    payloadRedacted: jsonb('payload_redacted')
      .$type<Record<string, unknown>>()
      .notNull()
      .default({}),
    payloadSha256: char('payload_sha256', { length: 64 }).notNull(),
    errorMessage: varchar('error_message', { length: 255 }),
    receivedAt: timestamp('received_at', { withTimezone: true }).notNull().defaultNow(),
    processedAt: timestamp('processed_at', { withTimezone: true }),
  },
  (t) => [uniqueIndex('uq_webhook_provider_event').on(t.providerCode, t.providerEventId)],
);

export const paymentProviderCustomers = pgTable(
  'payment_provider_customers',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    paymentProviderId: uuid('payment_provider_id')
      .notNull()
      .references(() => paymentProviders.id, { onDelete: 'restrict' }),
    providerCustomerId: varchar('provider_customer_id', { length: 190 }).notNull(),
    currency: char('currency', { length: 3 }).notNull(),
    hasActiveRecurringMandate: boolean('has_active_recurring_mandate').notNull().default(false),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    updatedAt: timestamp('updated_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_ppc_user_provider_currency').on(t.userId, t.paymentProviderId, t.currency),
    uniqueIndex('uq_ppc_provider_customer').on(t.paymentProviderId, t.providerCustomerId),
  ],
);

export const invoices = pgTable(
  'invoices',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    orderId: uuid('order_id').notNull(),
    paymentTransactionId: uuid('payment_transaction_id').notNull().unique(),
    subscriptionId: uuid('subscription_id'),
    invoiceNumber: varchar('invoice_number', { length: 36 }).notNull().unique(),
    currency: char('currency', { length: 3 }).notNull(),
    subtotalMinor: bigint('subtotal_minor', { mode: 'bigint' }).notNull(),
    discountMinor: bigint('discount_minor', { mode: 'bigint' }).notNull(),
    taxMinor: bigint('tax_minor', { mode: 'bigint' }).notNull(),
    totalMinor: bigint('total_minor', { mode: 'bigint' }).notNull(),
    customerNameSnapshot: varchar('customer_name_snapshot', { length: 160 }).notNull(),
    customerEmailSnapshot: varchar('customer_email_snapshot', { length: 255 }).notNull(),
    customerCountrySnapshot: char('customer_country_snapshot', { length: 2 }).notNull(),
    lineItems: jsonb('line_items').$type<unknown[]>().notNull(),
    pdfObjectKey: varchar('pdf_object_key', { length: 255 }),
    status: varchar('status', { length: 24 }).notNull().default('ISSUED'),
    issuedAt: timestamp('issued_at', { withTimezone: true }).notNull().defaultNow(),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_invoices_id_user').on(t.id, t.userId),
    foreignKey({
      name: 'fk_invoices_order_tenant',
      columns: [t.orderId, t.userId],
      foreignColumns: [orders.id, orders.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_invoices_tx_tenant',
      columns: [t.paymentTransactionId, t.userId],
      foreignColumns: [paymentTransactions.id, paymentTransactions.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_invoices_subscription_tenant',
      columns: [t.subscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
  ],
);

export const paymentRefunds = pgTable(
  'payment_refunds',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    paymentTransactionId: uuid('payment_transaction_id').notNull(),
    invoiceId: uuid('invoice_id'),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    approvedByUserId: uuid('approved_by_user_id').references(() => users.id, {
      onDelete: 'restrict',
    }),
    providerCode: varchar('provider_code', { length: 32 }).notNull(),
    providerRefundId: varchar('provider_refund_id', { length: 190 }),
    idempotencyKey: varchar('idempotency_key', { length: 128 }).notNull().unique(),
    currency: char('currency', { length: 3 }).notNull(),
    amountMinor: bigint('amount_minor', { mode: 'bigint' }).notNull(),
    reason: varchar('reason', { length: 255 }).notNull(),
    status: varchar('status', { length: 32 }).notNull().default('PENDING'),
    affiliateSecondsClawedBack: bigint('affiliate_seconds_clawed_back', { mode: 'bigint' })
      .notNull()
      .default(0n),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
    completedAt: timestamp('completed_at', { withTimezone: true }),
  },
  (t) => [
    uniqueIndex('uq_payment_refunds_provider_ref')
      .on(t.providerCode, t.providerRefundId)
      .where(sql`${t.providerRefundId} IS NOT NULL`),
    foreignKey({
      name: 'fk_payment_refunds_tx_tenant',
      columns: [t.paymentTransactionId, t.userId],
      foreignColumns: [paymentTransactions.id, paymentTransactions.userId],
    }).onDelete('restrict'),
    foreignKey({
      name: 'fk_payment_refunds_invoice_tenant',
      columns: [t.invoiceId, t.userId],
      foreignColumns: [invoices.id, invoices.userId],
    }).onDelete('restrict'),
  ],
);

export const affiliateCreditEvents = pgTable(
  'affiliate_credit_events',
  {
    id: uuid('id').primaryKey().$defaultFn(uuidv7),
    userId: uuid('user_id')
      .notNull()
      .references(() => users.id, { onDelete: 'restrict' }),
    referredUserId: uuid('referred_user_id').references(() => users.id, { onDelete: 'restrict' }),
    sourceOrderId: uuid('source_order_id').references(() => orders.id, { onDelete: 'restrict' }),
    sourcePaymentTransactionId: uuid('source_payment_transaction_id').references(
      () => paymentTransactions.id,
      { onDelete: 'restrict' },
    ),
    sourcePaymentRefundId: uuid('source_payment_refund_id').references(() => paymentRefunds.id, {
      onDelete: 'restrict',
    }),
    targetSubscriptionId: uuid('target_subscription_id'),
    eventType: varchar('event_type', { length: 24 }).notNull(),
    deltaBaseSeconds: bigint('delta_base_seconds', { mode: 'bigint' }).notNull(),
    appliedExtensionSeconds: bigint('applied_extension_seconds', { mode: 'bigint' })
      .notNull()
      .default(0n),
    balanceAfterBaseSeconds: bigint('balance_after_base_seconds', { mode: 'bigint' }).notNull(),
    metadata: jsonb('metadata').$type<Record<string, unknown>>().notNull().default({}),
    createdAt: timestamp('created_at', { withTimezone: true }).notNull().defaultNow(),
  },
  (t) => [
    uniqueIndex('uq_aff_earned_tx')
      .on(t.sourcePaymentTransactionId)
      .where(sql`${t.eventType} = 'EARNED'`),
    uniqueIndex('uq_aff_clawback_refund')
      .on(t.sourcePaymentRefundId)
      .where(sql`${t.eventType} = 'CLAWED_BACK'`),
    foreignKey({
      name: 'fk_aff_events_target_sub_tenant',
      columns: [t.targetSubscriptionId, t.userId],
      foreignColumns: [subscriptions.id, subscriptions.userId],
    }).onDelete('restrict'),
    index('idx_aff_events_user_time').on(t.userId, t.createdAt),
  ],
);
