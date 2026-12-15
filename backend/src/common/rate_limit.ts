import type { NextFunction, Request, Response } from 'express';
import { AppError } from './errors.ts';

interface WindowBucket {
  timestamps: number[];
  lastTouchedMs: number;
}

const MAX_BUCKET_ENTRIES = 10_000;
const MAX_NONCE_ENTRIES = 20_000;

export class SlidingWindowRateLimiter {
  private readonly buckets = new Map<string, WindowBucket>();
  private readonly nonces = new Map<string, number>();

  private evictBucketsIfNeeded(nowMs: number, maxAgeMs = 60 * 60_000): void {
    if (this.buckets.size < MAX_BUCKET_ENTRIES) return;
    for (const [k, b] of this.buckets.entries()) {
      if (nowMs - b.lastTouchedMs > maxAgeMs) {
        this.buckets.delete(k);
      }
    }
    while (this.buckets.size >= MAX_BUCKET_ENTRIES) {
      const oldestKey = this.buckets.keys().next().value;
      if (!oldestKey) break;
      this.buckets.delete(oldestKey);
    }
  }

  public check(key: string, maxRequests: number, windowMs: number, nowMs = Date.now()): {
    allowed: boolean;
    retryAfterSec: number;
    remaining: number;
  } {
    this.evictBucketsIfNeeded(nowMs, Math.max(windowMs, 15 * 60_000));
    const cutoff = nowMs - windowMs;
    const existing = this.buckets.get(key);
    const active = existing ? existing.timestamps.filter((t) => t > cutoff) : [];

    if (active.length >= maxRequests) {
      const oldest = active[0] ?? nowMs;
      const retryAfterSec = Math.max(1, Math.ceil((oldest + windowMs - nowMs) / 1000));
      this.buckets.set(key, { timestamps: active, lastTouchedMs: nowMs });
      return { allowed: false, retryAfterSec, remaining: 0 };
    }

    active.push(nowMs);
    this.buckets.set(key, { timestamps: active, lastTouchedMs: nowMs });
    return {
      allowed: true,
      retryAfterSec: 0,
      remaining: Math.max(0, maxRequests - active.length),
    };
  }

  /**
   * Registers a cryptographic nonce for replay protection; returns false if already seen within ttlMs.
   */
  public consumeNonceOnce(scopeKey: string, ttlMs: number, nowMs = Date.now()): boolean {
    for (const [k, exp] of this.nonces.entries()) {
      if (exp <= nowMs) {
        this.nonces.delete(k);
      }
    }
    while (this.nonces.size >= MAX_NONCE_ENTRIES) {
      const oldestKey = this.nonces.keys().next().value;
      if (!oldestKey) break;
      this.nonces.delete(oldestKey);
    }
    const existingExp = this.nonces.get(scopeKey);
    if (existingExp !== undefined && existingExp > nowMs) {
      return false;
    }
    this.nonces.set(scopeKey, nowMs + ttlMs);
    return true;
  }

  public resetAll(): void {
    this.buckets.clear();
    this.nonces.clear();
  }
}

export const globalRateLimiter = new SlidingWindowRateLimiter();

export function rateLimitMiddleware(options: {
  scope: string;
  maxRequests: number;
  windowMs: number;
  keyExtractor?: (req: Request) => string;
}) {
  return (req: Request, res: Response, next: NextFunction): void => {
    const actorKey = options.keyExtractor
      ? options.keyExtractor(req)
      : (req.auth?.userId ??
        (req as { agentAuth?: { deviceId?: string } }).agentAuth?.deviceId ??
        req.clientIp ??
        req.ip ??
        'unknown');
    const result = globalRateLimiter.check(
      `${options.scope}:${actorKey}`,
      options.maxRequests,
      options.windowMs,
    );
    res.setHeader('X-RateLimit-Remaining', String(result.remaining));
    if (!result.allowed) {
      res.setHeader('Retry-After', String(result.retryAfterSec));
      next(
        new AppError(
          429,
          'RATE_LIMITED',
          `Too many requests. Please retry after ${result.retryAfterSec} second(s).`,
        ),
      );
      return;
    }
    next();
  };
}
