import crypto from 'node:crypto';
import { customType } from 'drizzle-orm/pg-core';

/**
 * RFC 9562 compliant monotonic-friendly UUIDv7 generator using Node CSPRNG.
 */
export function uuidv7(nowMs: number = Date.now()): string {
  const bytes = crypto.randomBytes(16);
  const ts = BigInt(nowMs);

  bytes[0] = Number((ts >> 40n) & 0xffn);
  bytes[1] = Number((ts >> 32n) & 0xffn);
  bytes[2] = Number((ts >> 24n) & 0xffn);
  bytes[3] = Number((ts >> 16n) & 0xffn);
  bytes[4] = Number((ts >> 8n) & 0xffn);
  bytes[5] = Number(ts & 0xffn);

  // Version 7 (0111xxxx)
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x70;
  // Variant RFC 4122 / 9562 (10xxxxxx)
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;

  const hex = bytes.toString('hex');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20, 32)}`;
}

export const bytea = customType<{ data: Buffer; driverData: Buffer }>({
  dataType() {
    return 'bytea';
  },
});

export const USER_STATUSES = [
  'PENDING_VERIFICATION',
  'ACTIVE',
  'SUSPENDED',
  'DEACTIVATED',
] as const;

export const CURRENCIES = ['VND', 'USD'] as const;

export const BILLING_MODELS = ['TRIAL', 'RECURRING', 'FIXED_DURATION'] as const;

export const SUBSCRIPTION_STATUSES = [
  'PENDING',
  'ACTIVE',
  'PAST_DUE',
  'CANCELLED',
  'EXPIRED',
  'SUSPENDED',
  'REFUNDED',
  'SUPERSEDED',
] as const;

export const ORDER_TYPES = [
  'INITIAL_CHECKOUT',
  'RECURRING_RENEWAL',
  'PLAN_UPGRADE',
  'BILLING_MODEL_SWITCH',
] as const;

export const PAYMENT_STATUSES = [
  'PENDING',
  'PROCESSING',
  'SUCCEEDED',
  'FAILED',
  'REFUNDED',
  'CANCELLED',
] as const;

export const WEBHOOK_PROCESSING_STATUSES = [
  'PROCESSING',
  'SUCCEEDED',
  'IGNORED_DUPLICATE',
  'IGNORED_STALE',
  'QUARANTINED_MISMATCH',
  'FAILED',
] as const;

export const REFUND_STATUSES = [
  'PENDING',
  'PROCESSING',
  'PENDING_MANUAL_SETTLEMENT',
  'SUCCEEDED',
  'FAILED',
  'CANCELLED',
] as const;

export const AGENT_SHUTDOWN_POLICIES = [
  'DRAIN_AND_PROTECT',
  'PAUSE_ONLY',
  'FLATTEN_BOT_ON_KILL_SWITCH',
  'CLOSE_BOT_POSITIONS_MARKET',
  'LEAVE_AT_BROKER_SL_TP',
] as const;

/**
 * Exact 7 production strategy identifiers from `d:\MT5_Auto_Trader\config.py:20-28` (`TD-05` aligned).
 */
export const CANONICAL_STRATEGIES = [
  'AI_SUPER_SYNTHESIS',
  'TREND_PULLBACK_EMA',
  'SCALP_EMA_RIBBON_M5',
  'TURBO_MULTI_WAVE_SCALPER',
  'VOLATILITY_BREAKOUT',
  'MICRO_BREAKOUT_M1_M5',
  'BB_RSI_SNIPER_SCALP',
] as const;

export const CANONICAL_CATEGORIES = [
  'FOREX',
  'GOLD',
  'INDEX',
  'ENERGY',
  'CRYPTO',
] as const;

export const EXECUTION_JOB_STATUSES = [
  'CREATED',
  'QUEUED',
  'DELIVERED',
  'ACKNOWLEDGED',
  'VALIDATING',
  'EXECUTING',
  'SUCCEEDED',
  'FAILED',
  'UNKNOWN',
  'CANCELLED',
  'EXPIRED',
] as const;

export const EXECUTION_JOB_TYPES = [
  'START_AUTO_TRADE',
  'STOP_AUTO_TRADE',
  'APPLY_CONFIG',
  'KILL_SWITCH_FLATTEN_BOT',
  'KILL_SWITCH_FLATTEN_ALL',
  'CLOSE_BOT_POSITION',
  'RECONCILE_ACCOUNT',
] as const;
