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
