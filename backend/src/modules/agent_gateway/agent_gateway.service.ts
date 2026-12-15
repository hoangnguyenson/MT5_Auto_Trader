import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { globalRateLimiter } from '../../common/rate_limit.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withLookupBootstrapContext, withTenantContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import {
  generateOpaqueToken,
  sha256Hex,
  signDeviceAccessJwt,
  verifyEd25519DeviceSignature,
} from '../../security/crypto.ts';
import { getGlobalTradingSafetyPolicy } from '../admin/safety_policy.ts';
import { enforceWallClockSubscriptionExpiryInsideTx } from '../entitlements/entitlement.service.ts';
import {
  issueSignedEntitlementLeaseInsideTx,
  type RequestMeta,
} from '../licensing/licensing.service.ts';
import {
  assertZeroCredentialFields,
  buildDefaultAllowedSymbols,
} from '../mt5/mt5.service.ts';

export const AGENT_CLOCK_SKEW_TOLERANCE_MS = 60_000;
export const AGENT_NONCE_TTL_MS = 180_000;
const DEVICE_REFRESH_TOKEN_TTL_MS = 30 * 24 * 60 * 60 * 1000;

export interface AuthenticatedAgentContext {
  userId: string;
  deviceId: string;
  deviceSessionId: string;
  licenseId: string;
  agentId: string;
  agentVersion: string;
}

export function buildAgentRequestCanonicalString(params: {
  method: string;
  pathWithQuery: string;
  deviceId: string;
  timestampMs: string | number;
  nonce: string;
  rawBody: Buffer | string;
}): string {
  const bodyBuf = Buffer.isBuffer(params.rawBody)
    ? params.rawBody
    : Buffer.from(params.rawBody, 'utf8');
  return [
    params.method.toUpperCase(),
    params.pathWithQuery,
    params.deviceId,
    String(params.timestampMs),
    params.nonce,
    sha256Hex(bodyBuf),
  ].join('\n');
}

export function compareSemver(a: string, b: string): number {
  const pa = a.split('.').map((x) => Number.parseInt(x, 10) || 0);
  const pb = b.split('.').map((x) => Number.parseInt(x, 10) || 0);
  for (let i = 0; i < 3; i += 1) {
    const da = pa[i] ?? 0;
    const db = pb[i] ?? 0;
    if (da !== db) return da - db;
  }
  return 0;
}

export class AgentGatewayService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  /**
   * Rotates a single-use `device_sessions` refresh token with Ed25519 Proof-of-Possession
   * AND token-family reuse revocation trap (`ADR-008` / `AGENT_COMMUNICATION_PROTOCOL.md`).
   */
  public async refreshDeviceSession(params: {
    deviceIdHeader: string;
    timestampHeader: string;
    nonceHeader: string;
    signatureHeader: string;
    method: string;
    pathWithQuery: string;
    rawBody: Buffer;
    rawRefreshToken: string;
    meta: RequestMeta;
  }) {
    const tsMs = Number.parseInt(params.timestampHeader, 10);
    const nowMs = Date.now();
    if (!Number.isFinite(tsMs) || Math.abs(nowMs - tsMs) > AGENT_CLOCK_SKEW_TOLERANCE_MS) {
      throw new AppError(
        401,
        'CLOCK_SKEW_EXCEEDED',
        'Agent request timestamp is outside the 60-second clock window.',
        { serverTimeIso: new Date(nowMs).toISOString() },
      );
    }

    if (
      !params.nonceHeader ||
      params.nonceHeader.length < 16 ||
      !globalRateLimiter.consumeNonceOnce(
        `agent:${params.deviceIdHeader}:${params.nonceHeader}`,
        AGENT_NONCE_TTL_MS,
      )
    ) {
      throw new AppError(409, 'REPLAY_DETECTED', 'Agent request nonce has already been used.');
    }

    const refreshHash = sha256Hex(params.rawRefreshToken.trim());
    const resolved = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{
        user_id: string;
        device_id: string;
        device_session_id: string;
      }>(`SELECT * FROM public.fn_resolve_device_session_by_refresh_hash($1)`, [refreshHash]);
      return res.rows[0] ?? null;
    });

    if (!resolved || resolved.device_id !== params.deviceIdHeader) {
      throw new AppError(401, 'INVALID_DEVICE_REFRESH_TOKEN', 'Invalid device refresh token.');
    }

    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    const outcome = await withTenantContext(this.pool, resolved.user_id, async ({ client }) => {
      const devRes = await client.query<{
        id: string;
        public_key_pem: string;
        status: string;
      }>(
        `SELECT id, public_key_pem, status
           FROM public.devices
          WHERE id = $1 AND user_id = $2
          FOR UPDATE`,
        [resolved.device_id, resolved.user_id],
      );
      const dev = devRes.rows[0];
      if (!dev) {
        return { kind: 'INVALID_DEVICE' as const };
      }

      const canonical = buildAgentRequestCanonicalString({
        method: params.method,
        pathWithQuery: params.pathWithQuery,
        deviceId: params.deviceIdHeader,
        timestampMs: tsMs,
        nonce: params.nonceHeader,
        rawBody: params.rawBody,
      });
      if (
        !verifyEd25519DeviceSignature({
          publicKeyPem: dev.public_key_pem,
          canonicalMessage: canonical,
          signatureBase64: params.signatureHeader,
        })
      ) {
        return { kind: 'BAD_SIGNATURE' as const };
      }

      if (dev.status !== 'ACTIVE') {
        return { kind: 'DEVICE_INACTIVE' as const, deviceStatus: dev.status };
      }

      const sessRes = await client.query<{
        id: string;
        token_family_id: string;
        expires_at: Date;
        revoked_at: Date | null;
      }>(
        `SELECT id, token_family_id, expires_at, revoked_at
           FROM public.device_sessions
          WHERE id = $1 AND device_id = $2 AND user_id = $3
          FOR UPDATE`,
        [resolved.device_session_id, resolved.device_id, resolved.user_id],
      );
      const sess = sessRes.rows[0];
      if (!sess) {
        return { kind: 'INVALID_SESSION' as const };
      }

      // Reuse trap: presenting an already-rotated refresh token revokes the ENTIRE family + logs CLONE_SUSPECTED!
      if (sess.revoked_at !== null) {
        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'DEVICE_REFRESH_TOKEN_REUSE_DETECTED'
            WHERE user_id = $1 AND token_family_id = $2 AND revoked_at IS NULL`,
          [resolved.user_id, sess.token_family_id],
        );
        await client.query(
          `INSERT INTO public.device_events (id, device_id, user_id, event_type, ip_address, metadata)
           VALUES ($1, $2, $3, 'CLONE_SUSPECTED_TOKEN_REUSE', $4, $5::jsonb)`,
          [
            uuidv7(),
            resolved.device_id,
            resolved.user_id,
            params.meta.ipAddress,
            JSON.stringify({ tokenFamilyId: sess.token_family_id }),
          ],
        );
        await appendAuditLog(client, {
          actorUserId: resolved.user_id,
          actorRole: 'USER',
          tenantUserId: resolved.user_id,
          action: 'DEVICE_REFRESH_TOKEN_REUSE_DETECTED',
          targetType: 'device',
          targetId: resolved.device_id,
          ipAddress: params.meta.ipAddress,
          userAgent: params.meta.userAgent,
          requestId: params.meta.requestId,
        });
        return { kind: 'REUSE_DETECTED' as const };
      }

      if (sess.expires_at.getTime() <= Date.now()) {
        await client.query(
          `UPDATE public.device_sessions SET revoked_at = NOW(), revoke_reason = 'EXPIRED' WHERE id = $1`,
          [sess.id],
        );
        return { kind: 'EXPIRED' as const };
      }

      await client.query(
        `UPDATE public.device_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'ROTATED',
                last_refreshed_at = NOW()
          WHERE id = $1`,
        [sess.id],
      );

      const newSessionId = uuidv7();
      const newRawRefresh = generateOpaqueToken(36);
      const newRefreshHash = sha256Hex(newRawRefresh);
      const newExpiresAt = new Date(Date.now() + DEVICE_REFRESH_TOKEN_TTL_MS);

      await client.query(
        `INSERT INTO public.device_sessions (
           id, device_id, user_id, token_family_id, refresh_token_hash, ip_address, expires_at
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7)`,
        [
          newSessionId,
          resolved.device_id,
          resolved.user_id,
          sess.token_family_id,
          newRefreshHash,
          params.meta.ipAddress,
          newExpiresAt,
        ],
      );

      const leaseBundle = await issueSignedEntitlementLeaseInsideTx(
        client,
        resolved.user_id,
        resolved.device_id,
        globalSafety,
      );
      const accessJwt = signDeviceAccessJwt({
        userId: resolved.user_id,
        deviceId: resolved.device_id,
        deviceSessionId: newSessionId,
        licenseId: leaseBundle.licenseId,
        entitlementVersion: leaseBundle.signedLease.payload.entitlementVersion,
      });

      return {
        kind: 'SUCCESS' as const,
        deviceAccessToken: accessJwt.token,
        deviceAccessTokenExpiresAt: accessJwt.expiresAt.toISOString(),
        deviceRefreshToken: newRawRefresh,
        deviceRefreshTokenExpiresAt: newExpiresAt.toISOString(),
        signedEntitlementLease: leaseBundle.signedLease,
      };
    });

    if (outcome.kind === 'BAD_SIGNATURE') {
      throw new AppError(401, 'INVALID_AGENT_SIGNATURE', 'Ed25519 request signature invalid.');
    }
    if (outcome.kind === 'REUSE_DETECTED') {
      throw new AppError(
        401,
        'DEVICE_REFRESH_TOKEN_REUSE_DETECTED',
        'Device refresh token reuse detected; device session family revoked.',
      );
    }
    if (outcome.kind === 'DEVICE_INACTIVE') {
      throw new AppError(
        403,
        'DEVICE_REVOKED_OR_INACTIVE',
        `Device is ${outcome.deviceStatus} and cannot refresh sessions.`,
      );
    }
    if (outcome.kind !== 'SUCCESS') {
      throw new AppError(401, 'DEVICE_SESSION_EXPIRED', 'Device session expired or invalid.');
    }

    return outcome;
  }

  /**
   * Live local MT5 IPC ownership proof (`MED-02` Anti-Squatting):
   * Transitions `PENDING_AGENT_PROOF -> ACTIVE` (or creates & activates if first discovered locally),
   * strictly enforcing `allow_real_mt5` / `allow_demo_mt5` and `max_real_mt5_accounts` / `max_demo_mt5_accounts`!
   */
  public async verifyMt5AccountOwnershipFromAgent(
    ctx: AuthenticatedAgentContext,
    input: {
      mt5Login: string;
      brokerName: string;
      brokerServer: string;
      accountMode: 'DEMO' | 'REAL';
      accountCurrency: string;
      balance: number;
      equity: number;
      isPropFirm?: boolean;
      propFirmProfile?: string;
    },
    meta: RequestMeta,
  ) {
    assertZeroCredentialFields(input);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, ctx.userId);

      // Lock user row to serialize concurrent MT5 quota checks
      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [ctx.userId]);

      const entRes = await client.query<{
        can_execute_new_trades: boolean;
        allow_demo_mt5: boolean;
        allow_real_mt5: boolean;
        max_demo_mt5_accounts: number;
        max_real_mt5_accounts: number;
        max_lot_size: string | null;
        allowed_strategies: string[];
        allowed_categories: string[];
        allow_prop_firm_shield: boolean;
        compiled_features: Record<string, unknown>;
      }>(
        `SELECT can_execute_new_trades, allow_demo_mt5, allow_real_mt5,
                max_demo_mt5_accounts, max_real_mt5_accounts, max_lot_size,
                allowed_strategies, allowed_categories, allow_prop_firm_shield,
                compiled_features
           FROM public.subscription_entitlement_snapshots
          WHERE user_id = $1 AND is_current = TRUE
          LIMIT 1`,
        [ctx.userId],
      );
      const ent = entRes.rows[0];
      if (!ent || !ent.can_execute_new_trades) {
        throw new AppError(
          403,
          'ENTITLEMENT_DENIED',
          'Active subscription required to bind live MT5 accounts.',
        );
      }

      if (input.accountMode === 'REAL' && !ent.allow_real_mt5) {
        throw new AppError(
          403,
          'REAL_MT5_NOT_ENTITLED',
          'Your current plan supports MT5 Demo accounts only.',
        );
      }
      if (input.accountMode === 'DEMO' && !ent.allow_demo_mt5) {
        throw new AppError(403, 'DEMO_MT5_NOT_ENTITLED', 'Demo MT5 is not enabled on your plan.');
      }

      const existingRes = await client.query<{
        id: string;
        status: string;
        account_mode: 'DEMO' | 'REAL';
        is_prop_firm: boolean;
      }>(
        `SELECT id, status, account_mode, is_prop_firm
           FROM public.mt5_accounts
          WHERE user_id = $1 AND mt5_login = $2 AND broker_server = $3 AND status <> 'UNBOUND'
          FOR UPDATE`,
        [ctx.userId, input.mt5Login, input.brokerServer],
      );
      const existing = existingRes.rows[0] ?? null;

      if (existing?.status === 'SUSPENDED') {
        throw new AppError(
          403,
          'MT5_ACCOUNT_SUSPENDED',
          'This MT5 account has been administratively suspended and cannot be reactivated by the Agent.',
        );
      }

      if ((input.isPropFirm || existing?.is_prop_firm) && !ent.allow_prop_firm_shield) {
        throw new AppError(
          403,
          'PROP_FIRM_SHIELD_NOT_ENTITLED',
          'Prop-Firm Institutional Shield requires the PRO VIP subscription plan.',
        );
      }

      // Enforce quota for newly activating accounts
      if (!existing || existing.status !== 'ACTIVE') {
        const maxQuota =
          input.accountMode === 'REAL' ? ent.max_real_mt5_accounts : ent.max_demo_mt5_accounts;
        const countRes = await client.query<{ cnt: string }>(
          `SELECT COUNT(*)::TEXT AS cnt
             FROM public.mt5_accounts
            WHERE user_id = $1 AND account_mode = $2 AND status = 'ACTIVE'`,
          [ctx.userId, input.accountMode],
        );
        const activeCount = Number(countRes.rows[0]?.cnt ?? '0');
        if (activeCount >= maxQuota) {
          throw new AppError(
            409,
            'MT5_ACCOUNT_QUOTA_EXCEEDED',
            `Maximum active ${input.accountMode} MT5 accounts (${maxQuota}) reached for your subscription plan.`,
          );
        }
      }

      let accountId: string;
      await client.query('SAVEPOINT sp_mt5_ownership_claim');
      try {
        if (existing) {
          accountId = existing.id;
          await client.query(
            `UPDATE public.mt5_accounts
                SET agent_id = $2,
                    device_id = $3,
                    license_id = $4,
                    broker_name = $5,
                    account_mode = $6,
                    account_currency = $7,
                    is_prop_firm = COALESCE($8, is_prop_firm),
                    prop_firm_profile = COALESCE($9, prop_firm_profile),
                    status = 'ACTIVE',
                    ownership_verified_at = COALESCE(ownership_verified_at, NOW()),
                    connection_state = 'ONLINE',
                    latest_balance = $10,
                    latest_equity = $11,
                    last_synced_at = NOW()
              WHERE id = $1`,
            [
              accountId,
              ctx.agentId,
              ctx.deviceId,
              ctx.licenseId,
              input.brokerName,
              input.accountMode,
              input.accountCurrency.toUpperCase(),
              input.isPropFirm ?? null,
              input.propFirmProfile ?? null,
              input.balance.toFixed(2),
              input.equity.toFixed(2),
            ],
          );
        } else {
          accountId = uuidv7();
          await client.query(
            `INSERT INTO public.mt5_accounts (
               id, user_id, agent_id, device_id, license_id,
               mt5_login, broker_name, broker_server, account_mode, account_currency,
               is_prop_firm, prop_firm_profile, status, ownership_verified_at,
               connection_state, latest_balance, latest_equity, last_synced_at
             )
             VALUES (
               $1, $2, $3, $4, $5,
               $6, $7, $8, $9, $10,
               $11, $12, 'ACTIVE', NOW(),
               'ONLINE', $13, $14, NOW()
             )`,
            [
              accountId,
              ctx.userId,
              ctx.agentId,
              ctx.deviceId,
              ctx.licenseId,
              input.mt5Login,
              input.brokerName,
              input.brokerServer,
              input.accountMode,
              input.accountCurrency.toUpperCase(),
              Boolean(input.isPropFirm),
              input.propFirmProfile ?? 'AUTO_DETECT',
              input.balance.toFixed(2),
              input.equity.toFixed(2),
            ],
          );

          const defaultStrategy = ent.allowed_strategies.includes('AI_SUPER_SYNTHESIS')
            ? 'AI_SUPER_SYNTHESIS'
            : (ent.allowed_strategies[0] ?? 'TREND_PULLBACK_EMA');
          const defaultLot = Math.min(1.0, Number(ent.max_lot_size ?? '1.00') || 1.0).toFixed(2);
          const maxSymbolsSeed = Number(ent.compiled_features?.max_symbols ?? 2) || 2;
          const defaultSymbols = buildDefaultAllowedSymbols(ent.allowed_categories, maxSymbolsSeed);

          await client.query(
            `INSERT INTO public.trading_configurations (
               id, user_id, mt5_account_id, config_version, auto_trade_enabled,
               strategy_method, entry_timeframe, symbols, risk_per_trade_pct,
               max_lot_cap, max_open_trades, max_daily_dd_pct, max_total_dd_pct,
               kill_switch_scope, kill_switch_latched
             )
             VALUES (
               $1, $2, $3, 1, FALSE,
               $4, 'M15', $5::jsonb, '1.00',
               $6, 2, '5.00', '10.00',
               'BOT_POSITIONS_ONLY', FALSE
             )
             ON CONFLICT (mt5_account_id) DO NOTHING`,
            [
              uuidv7(),
              ctx.userId,
              accountId,
              defaultStrategy,
              JSON.stringify(defaultSymbols),
              defaultLot,
            ],
          );
        }
        await client.query('RELEASE SAVEPOINT sp_mt5_ownership_claim');
      } catch (err: unknown) {
        await client.query('ROLLBACK TO SAVEPOINT sp_mt5_ownership_claim');
        if ((err as { code?: string }).code === '23505') {
          throw new AppError(
            409,
            'MT5_ACCOUNT_ALREADY_ACTIVE_ELSEWHERE',
            'This MT5 login and broker server is already verified and active on another account.',
          );
        }
        throw err;
      }

      await appendAuditLog(client, {
        actorUserId: ctx.userId,
        actorRole: 'USER',
        tenantUserId: ctx.userId,
        action: 'MT5_ACCOUNT_AGENT_OWNERSHIP_VERIFIED',
        targetType: 'mt5_account',
        targetId: accountId,
        afterState: {
          mt5Login: input.mt5Login,
          brokerServer: input.brokerServer,
          accountMode: input.accountMode,
          agentId: ctx.agentId,
          status: 'ACTIVE',
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        mt5AccountId: accountId,
        status: 'ACTIVE',
        connectionState: 'ONLINE',
      };
    });
  }

  public async pollForAgent(ctx: AuthenticatedAgentContext, meta: RequestMeta) {
    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const leaseBundle = await issueSignedEntitlementLeaseInsideTx(
        client,
        ctx.userId,
        ctx.deviceId,
        globalSafety,
      );

      await client.query(
        `UPDATE public.agents
            SET status = 'ONLINE',
                agent_version = $2,
                last_heartbeat_at = NOW()
          WHERE id = $1 AND user_id = $3`,
        [ctx.agentId, ctx.agentVersion, ctx.userId],
      );

      await client.query(
        `UPDATE public.devices
            SET last_ip = $2,
                last_seen_at = NOW()
          WHERE id = $1 AND user_id = $3`,
        [ctx.deviceId, meta.ipAddress, ctx.userId],
      );

      // Reclaim stale DELIVERED jobs (>30s without ACK) and fetch QUEUED jobs for this agent
      const dueJobs = await client.query<{
        id: string;
        mt5_account_id: string;
        idempotency_key: string;
        job_type: string;
        strategy_id: string;
        config_version: number;
        payload: Record<string, unknown>;
        status: string;
        expires_at: Date;
      }>(
        `SELECT id, mt5_account_id, idempotency_key, job_type, strategy_id,
                config_version, payload, status, expires_at
           FROM public.execution_jobs
          WHERE agent_id = $1 AND user_id = $2
            AND expires_at > NOW()
            AND (
              status = 'QUEUED'
              OR (status = 'DELIVERED' AND delivered_at <= NOW() - INTERVAL '30 seconds')
            )
          ORDER BY created_at ASC
          LIMIT 20
          FOR UPDATE SKIP LOCKED`,
        [ctx.agentId, ctx.userId],
      );

      const deliveredJobs: Array<Record<string, unknown>> = [];
      for (const job of dueJobs.rows) {
        if (job.status === 'QUEUED') {
          await client.query(
            `UPDATE public.execution_jobs SET status = 'DELIVERED', delivered_at = NOW() WHERE id = $1`,
            [job.id],
          );
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, 'QUEUED', 'DELIVERED', 'AGENT', 'Delivered via /agent/poll')`,
            [uuidv7(), job.id, ctx.userId],
          );
        } else {
          await client.query(
            `UPDATE public.execution_jobs SET delivered_at = NOW() WHERE id = $1`,
            [job.id],
          );
        }
        deliveredJobs.push({
          jobId: job.id,
          mt5AccountId: job.mt5_account_id,
          idempotencyKey: job.idempotency_key,
          jobType: job.job_type,
          strategyId: job.strategy_id,
          configVersion: job.config_version,
          payload: job.payload,
          status: 'DELIVERED',
          expiresAt: job.expires_at.toISOString(),
        });
      }

      const configsRes = await client.query<{
        mt5_account_id: string;
        mt5_login: string;
        broker_server: string;
        account_status: string;
        config_version: number;
        auto_trade_enabled: boolean;
        strategy_method: string;
        entry_timeframe: string;
        symbols: string[];
        risk_per_trade_pct: string;
        max_lot_cap: string;
        max_open_trades: number;
        max_daily_dd_pct: string;
        max_total_dd_pct: string;
        kill_switch_scope: string;
        kill_switch_latched: boolean;
      }>(
        `SELECT m.id AS mt5_account_id, m.mt5_login, m.broker_server, m.status AS account_status,
                tc.config_version, tc.auto_trade_enabled, tc.strategy_method,
                tc.entry_timeframe, tc.symbols, tc.risk_per_trade_pct, tc.max_lot_cap,
                tc.max_open_trades, tc.max_daily_dd_pct, tc.max_total_dd_pct,
                tc.kill_switch_scope, tc.kill_switch_latched
           FROM public.mt5_accounts m
           JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id
          WHERE m.agent_id = $1 AND m.user_id = $2 AND m.status <> 'UNBOUND'`,
        [ctx.agentId, ctx.userId],
      );

      const killSwitchLatched = configsRes.rows.some((r) => r.kill_switch_latched);
      const clampedAccounts = configsRes.rows.map((r) => ({
        ...r,
        auto_trade_enabled: Boolean(
          r.auto_trade_enabled &&
            leaseBundle.canExecuteNewTrades &&
            globalSafety.globalTradingEnabled,
        ),
        risk_per_trade_pct: Math.min(
          Number(r.risk_per_trade_pct),
          globalSafety.maxRiskPerTradePctCeiling,
        ).toFixed(2),
        max_lot_cap: Math.min(Number(r.max_lot_cap), globalSafety.maxLotCapCeiling).toFixed(2),
        max_open_trades: Math.min(Number(r.max_open_trades), globalSafety.maxOpenPositionsCeiling),
        max_daily_dd_pct: Math.min(
          Number(r.max_daily_dd_pct),
          globalSafety.maxDailyLossPctCeiling,
        ).toFixed(2),
        max_total_dd_pct: Math.min(
          Number(r.max_total_dd_pct),
          globalSafety.maxTotalDdPctCeiling,
        ).toFixed(2),
      }));

      return {
        protocolVersion: 1,
        serverTimeIso: new Date().toISOString(),
        signedEntitlementLease: leaseBundle.signedLease,
        killSwitchLatched,
        accounts: clampedAccounts,
        jobs: deliveredJobs,
      };
    });
  }

  public async recordHeartbeat(
    ctx: AuthenticatedAgentContext,
    input: {
      mt5AccountId?: string;
      engineState: string;
      terminalRunning: boolean;
      brokerConnected: boolean;
      algoTradingEnabled: boolean;
      balance?: number;
      equity?: number;
      floatingPnl?: number;
      dailyDdPct?: number;
      overallDdPct?: number;
      openBotPositions?: number;
      latencyMs?: number;
    },
    meta: RequestMeta,
  ) {
    assertZeroCredentialFields(input);
    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const leaseBundle = await issueSignedEntitlementLeaseInsideTx(
        client,
        ctx.userId,
        ctx.deviceId,
        globalSafety,
      );

      await client.query(
        `UPDATE public.agents
            SET status = 'ONLINE',
                agent_version = $2,
                mt5_terminal_running = $3,
                broker_connected = $4,
                algo_trading_enabled = $5,
                last_heartbeat_at = NOW()
          WHERE id = $1 AND user_id = $6`,
        [
          ctx.agentId,
          ctx.agentVersion,
          input.terminalRunning,
          input.brokerConnected,
          input.algoTradingEnabled,
          ctx.userId,
        ],
      );

      if (input.mt5AccountId) {
        const boundAcc = await client.query<{ id: string }>(
          `SELECT id
             FROM public.mt5_accounts
            WHERE id = $1 AND user_id = $2 AND agent_id = $3 AND status <> 'UNBOUND'
            LIMIT 1`,
          [input.mt5AccountId, ctx.userId, ctx.agentId],
        );
        if (boundAcc.rowCount === 0) {
          throw new AppError(
            404,
            'MT5_ACCOUNT_NOT_BOUND_TO_AGENT',
            'Referenced mt5AccountId is not bound to this authenticated Agent.',
          );
        }

        const connState = !input.terminalRunning
          ? 'TERMINAL_OFFLINE'
          : !input.brokerConnected
            ? 'BROKER_DISCONNECTED'
            : 'ONLINE';

        await client.query(
          `UPDATE public.mt5_accounts
              SET connection_state = $3,
                  latest_balance = COALESCE($4, latest_balance),
                  latest_equity = COALESCE($5, latest_equity),
                  floating_pnl = COALESCE($6, floating_pnl),
                  daily_dd_pct = COALESCE($7, daily_dd_pct),
                  overall_dd_pct = COALESCE($8, overall_dd_pct),
                  open_bot_positions = COALESCE($9, open_bot_positions),
                  last_synced_at = NOW()
            WHERE id = $1 AND user_id = $2 AND agent_id = $10`,
          [
            input.mt5AccountId,
            ctx.userId,
            connState,
            input.balance !== undefined ? input.balance.toFixed(2) : null,
            input.equity !== undefined ? input.equity.toFixed(2) : null,
            input.floatingPnl !== undefined ? input.floatingPnl.toFixed(2) : null,
            input.dailyDdPct !== undefined ? input.dailyDdPct.toFixed(2) : null,
            input.overallDdPct !== undefined ? input.overallDdPct.toFixed(2) : null,
            input.openBotPositions ?? null,
            ctx.agentId,
          ],
        );
      }

      await client.query(
        `INSERT INTO public.agent_heartbeats (
           id, agent_id, user_id, device_id, mt5_account_id,
           agent_version, engine_state, terminal_running, broker_connected,
           equity_snapshot, open_positions_count, latency_ms, ip_address
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)`,
        [
          uuidv7(),
          ctx.agentId,
          ctx.userId,
          ctx.deviceId,
          input.mt5AccountId ?? null,
          ctx.agentVersion,
          input.engineState,
          input.terminalRunning,
          input.brokerConnected,
          input.equity !== undefined ? input.equity.toFixed(2) : null,
          input.openBotPositions ?? 0,
          input.latencyMs ?? null,
          meta.ipAddress,
        ],
      );

      return {
        recorded: true,
        serverTimeIso: new Date().toISOString(),
        signedEntitlementLease: leaseBundle.signedLease,
      };
    });
  }

  public async ingestAgentEvents(
    ctx: AuthenticatedAgentContext,
    events: Array<{
      eventUuid: string;
      mt5AccountId?: string;
      eventType: string;
      severity: 'INFO' | 'WARN' | 'ERROR' | 'CRITICAL';
      clientOrderId?: string;
      mt5Ticket?: number;
      mt5Retcode?: number;
      summary: string;
      payload?: Record<string, unknown>;
      occurredAt: string;
    }>,
  ) {
    assertZeroCredentialFields(events);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const uniqueAccountIds = [
        ...new Set(events.map((e) => e.mt5AccountId).filter((id): id is string => Boolean(id))),
      ];
      if (uniqueAccountIds.length > 0) {
        const boundCheck = await client.query<{ id: string }>(
          `SELECT id
             FROM public.mt5_accounts
            WHERE user_id = $1
              AND agent_id = $2
              AND status <> 'UNBOUND'
              AND id = ANY($3::uuid[])`,
          [ctx.userId, ctx.agentId, uniqueAccountIds],
        );
        if ((boundCheck.rowCount ?? 0) !== uniqueAccountIds.length) {
          throw new AppError(
            404,
            'MT5_ACCOUNT_NOT_BOUND_TO_AGENT',
            'One or more event mt5AccountId references are not bound to this authenticated Agent.',
          );
        }
      }

      let insertedCount = 0;
      for (const ev of events) {
        const ins = await client.query(
          `INSERT INTO public.agent_events (
             id, user_id, agent_id, mt5_account_id, event_uuid,
             eventType, severity, client_order_id, mt5_ticket, mt5_retcode,
             summary, payload, occurred_at
           )`.replace('eventType', 'event_type') +
            ` VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13)
              ON CONFLICT (event_uuid) DO NOTHING`,
          [
            uuidv7(),
            ctx.userId,
            ctx.agentId,
            ev.mt5AccountId ?? null,
            ev.eventUuid,
            ev.eventType,
            ev.severity,
            ev.clientOrderId ?? null,
            ev.mt5Ticket ?? null,
            ev.mt5Retcode ?? null,
            ev.summary,
            JSON.stringify(ev.payload ?? {}),
            new Date(ev.occurredAt),
          ],
        );
        insertedCount += ins.rowCount ?? 0;
      }
      return { receivedCount: events.length, insertedCount };
    });
  }

  public async acknowledgeJob(
    ctx: AuthenticatedAgentContext,
    jobId: string,
    enterValidating = true,
  ) {
    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const res = await client.query<{ id: string; status: string; expires_at: Date }>(
        `SELECT id, status, expires_at
           FROM public.execution_jobs
          WHERE id = $1 AND agent_id = $2 AND user_id = $3
          FOR UPDATE`,
        [jobId, ctx.agentId, ctx.userId],
      );
      const job = res.rows[0];
      if (!job) {
        throw new AppError(404, 'EXECUTION_JOB_NOT_FOUND', 'Execution job not found.');
      }
      if (job.status === 'CANCELLED' || job.status === 'EXPIRED') {
        throw new AppError(
          409,
          'JOB_ALREADY_CANCELLED_OR_EXPIRED',
          `Job is already ${job.status}.`,
        );
      }
      if (job.expires_at.getTime() <= Date.now()) {
        if (['CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING'].includes(job.status)) {
          await client.query(`UPDATE public.execution_jobs SET status = 'EXPIRED' WHERE id = $1`, [
            jobId,
          ]);
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, $4, 'EXPIRED', 'SYSTEM', 'Job expired before ACK')`,
            [uuidv7(), jobId, ctx.userId, job.status],
          );
        }
        return { expired: true as const };
      }

      let curStatus = job.status;
      if (curStatus === 'DELIVERED') {
        await client.query(
          `UPDATE public.execution_jobs SET status = 'ACKNOWLEDGED' WHERE id = $1`,
          [jobId],
        );
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, 'DELIVERED', 'ACKNOWLEDGED', 'AGENT', 'Persisted to local Agent SQLite journal')`,
          [uuidv7(), jobId, ctx.userId],
        );
        curStatus = 'ACKNOWLEDGED';
      }

      if (enterValidating && curStatus === 'ACKNOWLEDGED') {
        await client.query(`UPDATE public.execution_jobs SET status = 'VALIDATING' WHERE id = $1`, [
          jobId,
        ]);
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, 'ACKNOWLEDGED', 'VALIDATING', 'AGENT', 'Local pre-flight validation started')`,
          [uuidv7(), jobId, ctx.userId],
        );
        curStatus = 'VALIDATING';
      }

      return { expired: false as const, jobId, status: curStatus };
    }).then((out) => {
      if (out.expired) {
        throw new AppError(409, 'JOB_ALREADY_CANCELLED_OR_EXPIRED', 'Job has expired.');
      }
      return { jobId: out.jobId, status: out.status };
    });
  }

  /**
   * Mandatory Cloud Atomic CAS Claim Fence (`HIGH-05` / `TRADING_JOB_STATE_MACHINE.md`):
   * Atomically claims `DELIVERED | ACKNOWLEDGED | VALIDATING -> EXECUTING` before the local
   * Agent invokes `mt5.order_send()`. Once `EXECUTING`, `fn_enforce_execution_job_guards()`
   * forbids cancellation (`EXECUTING -> CANCELLED` is impossible), eliminating split-brain!
   */
  public async claimJobStartCas(ctx: AuthenticatedAgentContext, jobId: string) {
    const outcome = await withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, ctx.userId);

      const res = await client.query<{
        id: string;
        job_type: string;
        status: string;
        expires_at: Date;
      }>(
        `SELECT id, job_type, status, expires_at
           FROM public.execution_jobs
          WHERE id = $1 AND agent_id = $2 AND user_id = $3
          FOR UPDATE`,
        [jobId, ctx.agentId, ctx.userId],
      );
      const job = res.rows[0];
      if (!job) {
        return { kind: 'NOT_FOUND' as const };
      }

      if (job.status === 'EXECUTING') {
        return { kind: 'ALREADY_EXECUTING' as const, jobId: job.id };
      }

      if (job.status === 'CANCELLED' || job.status === 'EXPIRED') {
        return { kind: 'ABORT_CANCELLED_OR_EXPIRED' as const, status: job.status };
      }

      if (job.expires_at.getTime() <= Date.now()) {
        if (['CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING'].includes(job.status)) {
          await client.query(`UPDATE public.execution_jobs SET status = 'EXPIRED' WHERE id = $1`, [
            jobId,
          ]);
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, $4, 'EXPIRED', 'SYSTEM', 'Job expired at Cloud CAS claim fence')`,
            [uuidv7(), jobId, ctx.userId, job.status],
          );
        }
        return { kind: 'ABORT_CANCELLED_OR_EXPIRED' as const, status: 'EXPIRED' };
      }

      // If starting new trades (`START_AUTO_TRADE`), double-check entitlement at the exact CAS boundary!
      if (job.job_type === 'START_AUTO_TRADE') {
        const entRes = await client.query<{ can_execute_new_trades: boolean }>(
          `SELECT can_execute_new_trades
             FROM public.subscription_entitlement_snapshots
            WHERE user_id = $1 AND is_current = TRUE
            LIMIT 1`,
          [ctx.userId],
        );
        if (!entRes.rows[0]?.can_execute_new_trades) {
          if (job.status === 'DELIVERED') {
            await client.query(
              `UPDATE public.execution_jobs SET status = 'ACKNOWLEDGED' WHERE id = $1`,
              [jobId],
            );
          }
          await client.query(
            `UPDATE public.execution_jobs
                SET status = 'FAILED',
                    error_code = 'ENTITLEMENT_EXPIRED_AT_START',
                    safe_error_message = 'Subscription expired prior to execution claim'
              WHERE id = $1`,
            [jobId],
          );
          return { kind: 'ENTITLEMENT_DENIED' as const };
        }
      }

      if (!['DELIVERED', 'ACKNOWLEDGED', 'VALIDATING'].includes(job.status)) {
        return { kind: 'INVALID_STATE' as const, status: job.status };
      }

      let cur = job.status;
      if (cur === 'DELIVERED') {
        await client.query(
          `UPDATE public.execution_jobs SET status = 'ACKNOWLEDGED' WHERE id = $1`,
          [jobId],
        );
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, 'DELIVERED', 'ACKNOWLEDGED', 'AGENT', 'Auto-acknowledged on CAS start')`,
          [uuidv7(), jobId, ctx.userId],
        );
        cur = 'ACKNOWLEDGED';
      }
      if (cur === 'ACKNOWLEDGED') {
        await client.query(`UPDATE public.execution_jobs SET status = 'VALIDATING' WHERE id = $1`, [
          jobId,
        ]);
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, 'ACKNOWLEDGED', 'VALIDATING', 'AGENT', 'Validated on CAS start')`,
          [uuidv7(), jobId, ctx.userId],
        );
        cur = 'VALIDATING';
      }

      const upd = await client.query<{ started_at: Date }>(
        `UPDATE public.execution_jobs
            SET status = 'EXECUTING'
          WHERE id = $1 AND status = 'VALIDATING'
          RETURNING started_at`,
        [jobId],
      );
      await client.query(
        `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
         VALUES ($1, $2, $3, 'VALIDATING', 'EXECUTING', 'AGENT', 'Cloud CAS execution fence claimed')`,
        [uuidv7(), jobId, ctx.userId],
      );

      return {
        kind: 'CLAIMED' as const,
        jobId,
        startedAt: upd.rows[0]!.started_at.toISOString(),
      };
    });

    if (outcome.kind === 'NOT_FOUND') {
      throw new AppError(404, 'EXECUTION_JOB_NOT_FOUND', 'Execution job not found.');
    }
    if (outcome.kind === 'ABORT_CANCELLED_OR_EXPIRED') {
      throw new AppError(
        409,
        'JOB_ALREADY_CANCELLED_OR_EXPIRED',
        `Execution aborted safely: job is ${outcome.status}.`,
      );
    }
    if (outcome.kind === 'ENTITLEMENT_DENIED') {
      throw new AppError(
        403,
        'ENTITLEMENT_DENIED',
        'Subscription or license expired before execution start.',
      );
    }
    if (outcome.kind === 'INVALID_STATE') {
      throw new AppError(
        409,
        'INVALID_JOB_STATE_FOR_START',
        `Cannot claim execution from state ${outcome.status}.`,
      );
    }

    return {
      jobId,
      status: 'EXECUTING',
      startedAt:
        outcome.kind === 'CLAIMED' ? outcome.startedAt : new Date().toISOString(),
    };
  }

  public async completeOrReportUnknownJob(
    ctx: AuthenticatedAgentContext,
    jobId: string,
    input: {
      status: 'SUCCEEDED' | 'FAILED' | 'UNKNOWN';
      resultSummary?: Record<string, unknown>;
      errorCode?: string;
      safeErrorMessage?: string;
    },
    meta?: RequestMeta,
  ) {
    assertZeroCredentialFields(input.resultSummary);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const res = await client.query<{
        id: string;
        mt5_account_id: string;
        job_type: string;
        status: string;
      }>(
        `SELECT id, mt5_account_id, job_type, status
           FROM public.execution_jobs
          WHERE id = $1 AND agent_id = $2 AND user_id = $3
          FOR UPDATE`,
        [jobId, ctx.agentId, ctx.userId],
      );
      const job = res.rows[0];
      if (!job) {
        throw new AppError(404, 'EXECUTION_JOB_NOT_FOUND', 'Execution job not found.');
      }

      // Idempotent replay if already in exact target status
      if (job.status === input.status) {
        return { jobId, status: job.status, idempotentReplay: true };
      }

      // If agent failed local validation before calling /start (ACKNOWLEDGED | VALIDATING -> FAILED)
      if (
        input.status === 'FAILED' &&
        (job.status === 'DELIVERED' || job.status === 'ACKNOWLEDGED')
      ) {
        if (job.status === 'DELIVERED') {
          await client.query(
            `UPDATE public.execution_jobs SET status = 'ACKNOWLEDGED' WHERE id = $1`,
            [jobId],
          );
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, 'DELIVERED', 'ACKNOWLEDGED', 'AGENT', 'Acknowledged prior to validation failure')`,
            [uuidv7(), jobId, ctx.userId],
          );
        }
      }

      // Validate allowed transitions per fn_enforce_execution_job_guards():
      // EXECUTING -> SUCCEEDED | FAILED | UNKNOWN
      // UNKNOWN -> SUCCEEDED | FAILED (via 4-surface reconciliation!)
      // ACKNOWLEDGED / VALIDATING -> FAILED
      const curRes = await client.query<{ status: string }>(
        `SELECT status FROM public.execution_jobs WHERE id = $1`,
        [jobId],
      );
      const fromStatus = curRes.rows[0]!.status;

      const allowed =
        (fromStatus === 'EXECUTING' &&
          ['SUCCEEDED', 'FAILED', 'UNKNOWN'].includes(input.status)) ||
        (fromStatus === 'UNKNOWN' && ['SUCCEEDED', 'FAILED'].includes(input.status)) ||
        ((fromStatus === 'ACKNOWLEDGED' || fromStatus === 'VALIDATING') &&
          input.status === 'FAILED');

      if (!allowed) {
        throw new AppError(
          409,
          'INVALID_JOB_COMPLETION_TRANSITION',
          `Transition ${fromStatus} -> ${input.status} is not permitted.`,
        );
      }

      await client.query(
        `UPDATE public.execution_jobs
            SET status = $2,
                result_summary = COALESCE($3::jsonb, result_summary),
                error_code = $4,
                safe_error_message = $5
          WHERE id = $1`,
        [
          jobId,
          input.status,
          input.resultSummary ? JSON.stringify(input.resultSummary) : null,
          input.errorCode ?? null,
          input.safeErrorMessage ?? null,
        ],
      );

      await client.query(
        `INSERT INTO public.execution_job_events (
           id, job_id, user_id, from_status, to_status, actor_type, reason, metadata
         )
         VALUES ($1, $2, $3, $4, $5, 'AGENT', $6, $7::jsonb)`,
        [
          uuidv7(),
          jobId,
          ctx.userId,
          fromStatus,
          input.status,
          fromStatus === 'UNKNOWN'
            ? 'Resolved via 4-surface MT5 broker reconciliation'
            : (input.safeErrorMessage ?? `Agent reported ${input.status}`),
          JSON.stringify(input.resultSummary ?? {}),
        ],
      );

      // Reflect START_AUTO_TRADE / STOP_AUTO_TRADE / KILL_SWITCH_* on trading_configurations
      if (input.status === 'SUCCEEDED') {
        if (job.job_type === 'START_AUTO_TRADE') {
          await client.query(
            `UPDATE public.trading_configurations
                SET auto_trade_enabled = TRUE
              WHERE mt5_account_id = $1 AND user_id = $2 AND kill_switch_latched = FALSE`,
            [job.mt5_account_id, ctx.userId],
          );
        } else if (
          job.job_type === 'STOP_AUTO_TRADE' ||
          job.job_type === 'KILL_SWITCH_FLATTEN_BOT' ||
          job.job_type === 'KILL_SWITCH_FLATTEN_ALL'
        ) {
          await client.query(
            `UPDATE public.trading_configurations
                SET auto_trade_enabled = FALSE
              WHERE mt5_account_id = $1 AND user_id = $2`,
            [job.mt5_account_id, ctx.userId],
          );
        }
      }

      if (fromStatus === 'UNKNOWN' || job.job_type.startsWith('KILL_SWITCH_')) {
        await appendAuditLog(client, {
          actorUserId: ctx.userId,
          actorRole: 'USER',
          tenantUserId: ctx.userId,
          action:
            fromStatus === 'UNKNOWN'
              ? 'EXECUTION_JOB_RECONCILED_FROM_UNKNOWN'
              : 'KILL_SWITCH_JOB_FINALIZED',
          targetType: 'execution_job',
          targetId: jobId,
          beforeState: { status: fromStatus, jobType: job.job_type },
          afterState: {
            status: input.status,
            jobType: job.job_type,
            errorCode: input.errorCode ?? null,
            resultSummary: input.resultSummary ?? null,
          },
          ipAddress: meta?.ipAddress,
          userAgent: meta?.userAgent,
          requestId: meta?.requestId ?? uuidv7(),
        });
      }

      return {
        jobId,
        fromStatus,
        status: input.status,
        reconciledFromUnknown: fromStatus === 'UNKNOWN',
      };
    });
  }
}
