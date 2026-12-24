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
import {
  AGENT_CLOCK_SKEW_TOLERANCE_MS,
  AGENT_NONCE_TTL_MS,
  buildAgentRequestCanonicalString,
} from '../agent_gateway/agent_gateway.service.ts';
import {
  assertZeroCommodityCredentialFields,
  type CapitalTierCode,
  classifyCapitalTierInsideTx,
  issueSignedCommodityRiskPolicyInsideTx,
} from '../commodity/commodity.service.ts';
import {
  issueSignedEntitlementLeaseInsideTx,
  type RequestMeta,
} from '../licensing/licensing.service.ts';

const DEVICE_REFRESH_TOKEN_TTL_MS = 30 * 24 * 60 * 60 * 1000;

export interface AuthenticatedCommodityAgentContext {
  userId: string;
  deviceId: string;
  deviceSessionId: string;
  licenseId: string;
  licenseActivationId: string;
  commodityAgentId: string;
  agentVersion: string;
}

export class CommodityAgentGatewayService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  public async refreshCommodityDeviceSession(params: {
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
        'Commodity Agent request timestamp is outside the 60-second clock window.',
        { serverTimeIso: new Date(nowMs).toISOString() },
      );
    }

    if (
      !params.nonceHeader ||
      params.nonceHeader.length < 16 ||
      !globalRateLimiter.consumeNonceOnce(
        `cmdty-agent:${params.deviceIdHeader}:${params.nonceHeader}`,
        AGENT_NONCE_TTL_MS,
      )
    ) {
      throw new AppError(409, 'REPLAY_DETECTED', 'Commodity Agent request nonce already used.');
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
      if (!dev) return { kind: 'INVALID_DEVICE' as const };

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
      if (!sess) return { kind: 'INVALID_SESSION' as const };

      if (sess.revoked_at !== null) {
        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'DEVICE_REFRESH_TOKEN_REUSE_DETECTED'
            WHERE user_id = $1 AND token_family_id = $2 AND revoked_at IS NULL`,
          [resolved.user_id, sess.token_family_id],
        );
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
        audience: 'commodity-agent',
      });

      return {
        kind: 'SUCCESS' as const,
        serverTimeIso: new Date().toISOString(),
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
        'Device refresh token reuse detected; session family revoked.',
      );
    }
    if (outcome.kind === 'DEVICE_INACTIVE') {
      throw new AppError(403, 'DEVICE_REVOKED_OR_INACTIVE', 'Device is inactive or revoked.');
    }
    if (outcome.kind !== 'SUCCESS') {
      throw new AppError(401, 'DEVICE_SESSION_EXPIRED', 'Device session expired or invalid.');
    }

    return outcome;
  }

  public async verifyCommodityAccountFromAgent(
    ctx: AuthenticatedCommodityAgentContext,
    input: {
      providerCode?: string;
      memberCode?: string;
      externalAccountId: string;
      accountMode: 'PAPER' | 'DEMO' | 'LIVE';
      currency: 'VND' | 'USD';
      fxRateUsdVnd: number;
      balance: number;
      equity: number;
      marginUsed: number;
      marginAvailable: number;
    },
    meta: RequestMeta,
  ) {
    assertZeroCommodityCredentialFields(input);

    const platformLiveGate =
      String(process.env.COMMODITY_LIVE_TRADING_APPROVED ?? '').toLowerCase() === 'true';
    if (input.accountMode === 'LIVE' && !platformLiveGate) {
      throw new AppError(
        403,
        'COMMODITY_LIVE_GATE_BLOCKED',
        'Live production trading is currently gated (Compliance Gates A–D required).',
      );
    }

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const providerCode = (input.providerCode ?? 'PAPER_SIM').toUpperCase();
      const brokerRes = await client.query<{ id: string }>(
        `SELECT id FROM public.commodity_brokers WHERE provider_code = $1 LIMIT 1`,
        [providerCode],
      );
      const broker = brokerRes.rows[0];
      if (!broker) {
        throw new AppError(404, 'COMMODITY_BROKER_NOT_FOUND', `Unknown broker ${providerCode}.`);
      }

      const equityVndBig = BigInt(
        Math.max(
          0,
          Math.round(
            input.currency === 'VND' ? input.equity : input.equity * input.fxRateUsdVnd,
          ),
        ),
      );

      const existingAccRes = await client.query<{
        id: string;
        connection_id: string;
        assigned_capital_tier: CapitalTierCode;
      }>(
        `SELECT a.id, a.connection_id, a.assigned_capital_tier
           FROM public.commodity_accounts a
           JOIN public.commodity_broker_connections c ON c.id = a.connection_id
          WHERE a.user_id = $1 AND c.broker_id = $2 AND a.external_account_id = $3
          FOR UPDATE`,
        [ctx.userId, broker.id, input.externalAccountId],
      );

      const existing = existingAccRes.rows[0] ?? null;
      const tierInfo = await classifyCapitalTierInsideTx(
        client,
        equityVndBig,
        existing?.assigned_capital_tier ?? null,
      );

      let accountId: string;
      if (existing) {
        accountId = existing.id;
        await client.query(
          `UPDATE public.commodity_accounts
              SET commodity_agent_id = $2,
                  account_mode = $3,
                  currency = $4,
                  fx_rate_usd_vnd = $5,
                  latest_balance = $6,
                  latest_equity = $7,
                  latest_equity_vnd = $8,
                  margin_used = $9,
                  margin_available = $10,
                  assigned_capital_tier = $11,
                  last_synced_at = NOW()
            WHERE id = $1 AND user_id = $12`,
          [
            accountId,
            ctx.commodityAgentId,
            input.accountMode,
            input.currency,
            input.fxRateUsdVnd.toFixed(2),
            input.balance.toFixed(2),
            input.equity.toFixed(2),
            equityVndBig.toString(),
            input.marginUsed.toFixed(2),
            input.marginAvailable.toFixed(2),
            tierInfo.tierCode,
            ctx.userId,
          ],
        );
      } else {
        const connId = uuidv7();
        await client.query(
          `INSERT INTO public.commodity_broker_connections (
             id, user_id, broker_id, auth_mode, status, member_code, local_vault_secret_ref
           )
           VALUES ($1, $2, $3, 'LOCAL_DPAPI_VAULT', 'ACTIVE', $4, 'dpapi://local/commodity_agent')`,
          [connId, ctx.userId, broker.id, input.memberCode ?? null],
        );

        accountId = uuidv7();
        await client.query(
          `INSERT INTO public.commodity_accounts (
             id, user_id, connection_id, commodity_agent_id, external_account_id,
             account_mode, currency, fx_rate_usd_vnd, latest_balance, latest_equity,
             latest_equity_vnd, margin_used, margin_available, assigned_capital_tier,
             status, last_synced_at
           )
           VALUES (
             $1, $2, $3, $4, $5,
             $6, $7, $8, $9, $10,
             $11, $12, $13, $14,
             'ACTIVE', NOW()
           )`,
          [
            accountId,
            ctx.userId,
            connId,
            ctx.commodityAgentId,
            input.externalAccountId,
            input.accountMode,
            input.currency,
            input.fxRateUsdVnd.toFixed(2),
            input.balance.toFixed(2),
            input.equity.toFixed(2),
            equityVndBig.toString(),
            input.marginUsed.toFixed(2),
            input.marginAvailable.toFixed(2),
            tierInfo.tierCode,
          ],
        );

        await client.query(
          `INSERT INTO public.commodity_risk_profiles (
             id, user_id, account_id, version
           )
           VALUES ($1, $2, $3, 1)
           ON CONFLICT (account_id) DO NOTHING`,
          [uuidv7(), ctx.userId, accountId],
        );
      }

      const signedPolicy = await issueSignedCommodityRiskPolicyInsideTx(
        client,
        ctx.userId,
        accountId,
      );

      await appendAuditLog(client, {
        actorUserId: ctx.userId,
        actorRole: 'USER',
        tenantUserId: ctx.userId,
        action: 'COMMODITY_AGENT_ACCOUNT_VERIFIED',
        targetType: 'commodity_account',
        targetId: accountId,
        afterState: {
          externalAccountId: input.externalAccountId,
          equityVnd: equityVndBig.toString(),
          assignedCapitalTier: tierInfo.tierCode,
          commodityAgentId: ctx.commodityAgentId,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        serverTimeIso: new Date().toISOString(),
        commodityAccountId: accountId,
        assignedCapitalTier: tierInfo.tierCode,
        signedRiskPolicy: signedPolicy,
      };
    });
  }

  public async pollForCommodityAgent(ctx: AuthenticatedCommodityAgentContext, meta: RequestMeta) {
    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const leaseBundle = await issueSignedEntitlementLeaseInsideTx(
        client,
        ctx.userId,
        ctx.deviceId,
        globalSafety,
      );

      await client.query(
        `UPDATE public.commodity_agents
            SET status = 'ONLINE',
                agent_version = $2,
                last_heartbeat_at = NOW()
          WHERE id = $1 AND user_id = $3`,
        [ctx.commodityAgentId, ctx.agentVersion, ctx.userId],
      );

      await client.query(
        `UPDATE public.devices SET last_ip = $2, last_seen_at = NOW() WHERE id = $1 AND user_id = $3`,
        [ctx.deviceId, meta.ipAddress, ctx.userId],
      );

      const dueJobs = await client.query<{
        id: string;
        account_id: string;
        idempotency_key: string;
        job_type: string;
        policy_version: number;
        payload: Record<string, unknown>;
        status: string;
        expires_at: Date;
      }>(
        `SELECT id, account_id, idempotency_key, job_type, policy_version, payload, status, expires_at
           FROM public.commodity_execution_jobs
          WHERE commodity_agent_id = $1 AND user_id = $2
            AND expires_at > NOW()
            AND (
              status = 'QUEUED'
              OR (status = 'DELIVERED' AND delivered_at <= NOW() - INTERVAL '30 seconds')
            )
          ORDER BY created_at ASC
          LIMIT 20
          FOR UPDATE SKIP LOCKED`,
        [ctx.commodityAgentId, ctx.userId],
      );

      const deliveredJobs: Array<Record<string, unknown>> = [];
      for (const job of dueJobs.rows) {
        if (job.status === 'QUEUED') {
          await client.query(
            `UPDATE public.commodity_execution_jobs SET status = 'DELIVERED', delivered_at = NOW() WHERE id = $1`,
            [job.id],
          );
          await client.query(
            `INSERT INTO public.commodity_execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, 'QUEUED', 'DELIVERED', 'COMMODITY_AGENT', 'Delivered via /commodity-agent/poll')`,
            [uuidv7(), job.id, ctx.userId],
          );
        }
        deliveredJobs.push({
          jobId: job.id,
          accountId: job.account_id,
          idempotencyKey: job.idempotency_key,
          jobType: job.job_type,
          policyVersion: job.policy_version,
          payload: job.payload,
          status: 'DELIVERED',
          expiresAt: job.expires_at.toISOString(),
        });
      }

      const accRows = await client.query<{ id: string }>(
        `SELECT id FROM public.commodity_accounts WHERE commodity_agent_id = $1 AND user_id = $2 AND status = 'ACTIVE'`,
        [ctx.commodityAgentId, ctx.userId],
      );
      const signedPolicies = [];
      for (const row of accRows.rows) {
        signedPolicies.push(
          await issueSignedCommodityRiskPolicyInsideTx(client, ctx.userId, row.id),
        );
      }

      const instrumentsRes = await client.query(
        `SELECT i.id, i.symbol, i.contract_month_code, i.exchange, i.product_group, i.settlement_type,
                s.version AS spec_version, s.tick_size, s.tick_value, s.contract_size,
                s.effective_initial_margin_vnd, s.maintenance_margin_vnd, s.fee_per_lot_vnd,
                s.first_notice_date, s.mandatory_close_at
           FROM public.commodity_instruments i
           JOIN public.commodity_contract_specs s ON s.instrument_id = i.id AND s.is_current = TRUE
          WHERE i.status = 'ACTIVE'`,
      );

      return {
        protocolVersion: 1,
        serverTimeIso: new Date().toISOString(),
        signedEntitlementLease: leaseBundle.signedLease,
        signedRiskPolicies: signedPolicies,
        instruments: instrumentsRes.rows,
        jobs: deliveredJobs,
      };
    });
  }

  public async recordHeartbeatAndSnapshots(
    ctx: AuthenticatedCommodityAgentContext,
    input: {
      accountId?: string;
      engineState: string;
      brokerConnected: boolean;
      feedLatencyMs?: number;
      orderLatencyMs?: number;
      reconciliationDriftCount?: number;
      balance?: number;
      equity?: number;
      equityVnd?: number;
      marginUsed?: number;
      marginAvailable?: number;
      exposureVnd?: number;
      marginRatioPct?: number;
      drawdownPct?: number;
    },
  ) {
    assertZeroCommodityCredentialFields(input);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      await client.query(
        `UPDATE public.commodity_agents
            SET status = 'ONLINE',
                broker_connected = $2,
                last_heartbeat_at = NOW()
          WHERE id = $1 AND user_id = $3`,
        [ctx.commodityAgentId, input.brokerConnected, ctx.userId],
      );

      await client.query(
        `INSERT INTO public.commodity_agent_heartbeats (
           id, user_id, commodity_agent_id, account_id, engine_state,
           broker_connected, feed_latency_ms, order_latency_ms,
           reconciliation_drift_count, equity_vnd_snapshot
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)`,
        [
          uuidv7(),
          ctx.userId,
          ctx.commodityAgentId,
          input.accountId ?? null,
          input.engineState,
          input.brokerConnected,
          input.feedLatencyMs ?? null,
          input.orderLatencyMs ?? null,
          input.reconciliationDriftCount ?? 0,
          input.equityVnd !== undefined ? Math.round(input.equityVnd).toString() : null,
        ],
      );

      let updatedTier: CapitalTierCode | null = null;
      if (input.accountId && input.equityVnd !== undefined) {
        const accRes = await client.query<{ assigned_capital_tier: CapitalTierCode }>(
          `SELECT assigned_capital_tier FROM public.commodity_accounts WHERE id = $1 AND user_id = $2 FOR UPDATE`,
          [input.accountId, ctx.userId],
        );
        if (accRes.rows[0]) {
          const eqVndBig = BigInt(Math.max(0, Math.round(input.equityVnd)));
          const tierInfo = await classifyCapitalTierInsideTx(
            client,
            eqVndBig,
            accRes.rows[0].assigned_capital_tier,
          );
          updatedTier = tierInfo.tierCode;

          await client.query(
            `UPDATE public.commodity_accounts
                SET latest_balance = COALESCE($3, latest_balance),
                    latest_equity = COALESCE($4, latest_equity),
                    latest_equity_vnd = $5,
                    margin_used = COALESCE($6, margin_used),
                    margin_available = COALESCE($7, margin_available),
                    assigned_capital_tier = $8,
                    last_synced_at = NOW()
              WHERE id = $1 AND user_id = $2`,
            [
              input.accountId,
              ctx.userId,
              input.balance !== undefined ? input.balance.toFixed(2) : null,
              input.equity !== undefined ? input.equity.toFixed(2) : null,
              eqVndBig.toString(),
              input.marginUsed !== undefined ? input.marginUsed.toFixed(2) : null,
              input.marginAvailable !== undefined ? input.marginAvailable.toFixed(2) : null,
              updatedTier,
            ],
          );

          await client.query(
            `INSERT INTO public.commodity_account_snapshots (
               id, user_id, account_id, balance, equity, equity_vnd, margin_used, margin_available
             )
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8)`,
            [
              uuidv7(),
              ctx.userId,
              input.accountId,
              (input.balance ?? input.equity ?? 0).toFixed(2),
              (input.equity ?? 0).toFixed(2),
              eqVndBig.toString(),
              (input.marginUsed ?? 0).toFixed(2),
              (input.marginAvailable ?? 0).toFixed(2),
            ],
          );

          await client.query(
            `INSERT INTO public.commodity_risk_snapshots (
               id, user_id, account_id, exposure_vnd, margin_ratio, drawdown, active_capital_tier
             )
             VALUES ($1, $2, $3, $4, $5, $6, $7)`,
            [
              uuidv7(),
              ctx.userId,
              input.accountId,
              Math.round(input.exposureVnd ?? 0).toString(),
              (input.marginRatioPct ?? 0).toFixed(2),
              (input.drawdownPct ?? 0).toFixed(2),
              updatedTier,
            ],
          );
        }
      }

      return {
        serverTimeIso: new Date().toISOString(),
        recorded: true,
        activeCapitalTier: updatedTier,
      };
    });
  }

  public async syncAgentExecutionState(
    ctx: AuthenticatedCommodityAgentContext,
    input: {
      accountId: string;
      orders?: Array<{
        clientOrderId: string;
        externalOrderId?: string;
        symbol: string;
        side: 'BUY' | 'SELL';
        type: 'MARKET' | 'LIMIT' | 'STOP' | 'STOP_LIMIT';
        qty: number;
        filledQty?: number;
        price?: string;
        status: string;
        rejectReason?: string;
      }>;
      fills?: Array<{
        clientOrderId: string;
        externalExecutionId: string;
        qty: number;
        price: string;
        fee?: string;
        executedAt: string;
      }>;
      positions?: Array<{
        symbol: string;
        side: 'LONG' | 'SHORT' | 'FLAT';
        qty: number;
        avgPrice: string;
        unrealizedPnlVnd?: string;
      }>;
      events?: Array<{
        eventUuid: string;
        clientOrderId?: string;
        eventType: string;
        brokerEventId?: string;
        payload?: Record<string, unknown>;
      }>;
    },
  ) {
    assertZeroCommodityCredentialFields(input);

    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const accRes = await client.query<{ broker_id: string }>(
        `SELECT c.broker_id
           FROM public.commodity_accounts a
           JOIN public.commodity_broker_connections c ON c.id = a.connection_id
          WHERE a.id = $1 AND a.user_id = $2`,
        [input.accountId, ctx.userId],
      );
      const brokerId = accRes.rows[0]?.broker_id;
      if (!brokerId) {
        throw new AppError(404, 'COMMODITY_ACCOUNT_NOT_FOUND', 'Commodity account not found.');
      }

      const orderIdByClientId = new Map<string, string>();

      for (const ord of input.orders ?? []) {
        const instRes = await client.query<{ id: string }>(
          `SELECT id FROM public.commodity_instruments
            WHERE upper(symbol) = upper($1) OR upper(contract_month_code) = upper($1)
            LIMIT 1`,
          [ord.symbol],
        );
        const instId = instRes.rows[0]?.id;
        if (!instId) continue;

        const upRes = await client.query<{ id: string }>(
          `INSERT INTO public.commodity_orders (
             id, user_id, broker_id, account_id, instrument_id,
             client_order_id, external_order_id, side, type, qty,
             filled_qty, price, status, reject_reason
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
           ON CONFLICT (account_id, client_order_id) DO UPDATE
             SET external_order_id = COALESCE(EXCLUDED.external_order_id, public.commodity_orders.external_order_id),
                 filled_qty = EXCLUDED.filled_qty,
                 price = COALESCE(EXCLUDED.price, public.commodity_orders.price),
                 status = EXCLUDED.status,
                 reject_reason = COALESCE(EXCLUDED.reject_reason, public.commodity_orders.reject_reason)
           RETURNING id`,
          [
            uuidv7(),
            ctx.userId,
            brokerId,
            input.accountId,
            instId,
            ord.clientOrderId,
            ord.externalOrderId ?? null,
            ord.side,
            ord.type,
            ord.qty,
            ord.filledQty ?? 0,
            ord.price ?? null,
            ord.status,
            ord.rejectReason ?? null,
          ],
        );
        orderIdByClientId.set(ord.clientOrderId, upRes.rows[0]!.id);
      }

      for (const fill of input.fills ?? []) {
        let ordId = orderIdByClientId.get(fill.clientOrderId);
        if (!ordId) {
          const r = await client.query<{ id: string }>(
            `SELECT id FROM public.commodity_orders WHERE account_id = $1 AND client_order_id = $2`,
            [input.accountId, fill.clientOrderId],
          );
          ordId = r.rows[0]?.id;
        }
        if (!ordId) continue;

        await client.query(
          `INSERT INTO public.commodity_fills (
             id, user_id, account_id, order_id, external_execution_id,
             qty, price, fee, executed_at
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::timestamptz)
           ON CONFLICT (account_id, external_execution_id) DO NOTHING`,
          [
            uuidv7(),
            ctx.userId,
            input.accountId,
            ordId,
            fill.externalExecutionId,
            fill.qty,
            fill.price,
            fill.fee ?? '0',
            fill.executedAt,
          ],
        );
      }

      for (const pos of input.positions ?? []) {
        const instRes = await client.query<{ id: string }>(
          `SELECT id FROM public.commodity_instruments
            WHERE upper(symbol) = upper($1) OR upper(contract_month_code) = upper($1)
            LIMIT 1`,
          [pos.symbol],
        );
        const instId = instRes.rows[0]?.id;
        if (!instId) continue;

        await client.query(
          `INSERT INTO public.commodity_positions (
             id, user_id, account_id, instrument_id, side, qty, avg_price, unrealized_pnl_vnd
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
           ON CONFLICT (account_id, instrument_id, side) DO UPDATE
             SET qty = EXCLUDED.qty,
                 avg_price = EXCLUDED.avg_price,
                 unrealized_pnl_vnd = EXCLUDED.unrealized_pnl_vnd`,
          [
            uuidv7(),
            ctx.userId,
            input.accountId,
            instId,
            pos.side,
            pos.qty,
            pos.avgPrice,
            pos.unrealizedPnlVnd ?? '0',
          ],
        );
      }

      for (const ev of input.events ?? []) {
        const ordId = ev.clientOrderId ? (orderIdByClientId.get(ev.clientOrderId) ?? null) : null;
        await client.query(
          `INSERT INTO public.commodity_execution_events (
             id, user_id, account_id, order_id, event_uuid, event_type, broker_event_id, payload_redacted
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
           ON CONFLICT (event_uuid) DO NOTHING`,
          [
            uuidv7(),
            ctx.userId,
            input.accountId,
            ordId,
            ev.eventUuid,
            ev.eventType,
            ev.brokerEventId ?? null,
            JSON.stringify(ev.payload ?? {}),
          ],
        );
      }

      return {
        serverTimeIso: new Date().toISOString(),
        syncedOrders: (input.orders ?? []).length,
        syncedFills: (input.fills ?? []).length,
        syncedPositions: (input.positions ?? []).length,
      };
    });
  }

  public async transitionCommodityJob(
    ctx: AuthenticatedCommodityAgentContext,
    jobId: string,
    phase: 'ACK' | 'START' | 'COMPLETE',
    input?: {
      status?: 'SUCCEEDED' | 'FAILED' | 'UNKNOWN';
      resultSummary?: Record<string, unknown>;
      errorCode?: string;
      safeErrorMessage?: string;
    },
  ) {
    return withTenantContext(this.pool, ctx.userId, async ({ client }) => {
      const jobRes = await client.query<{ status: string }>(
        `SELECT status FROM public.commodity_execution_jobs
          WHERE id = $1 AND user_id = $2 AND commodity_agent_id = $3
          FOR UPDATE`,
        [jobId, ctx.userId, ctx.commodityAgentId],
      );
      const job = jobRes.rows[0];
      if (!job) {
        throw new AppError(404, 'COMMODITY_JOB_NOT_FOUND', 'Commodity execution job not found.');
      }

      if (phase === 'ACK') {
        if (job.status === 'DELIVERED') {
          await client.query(
            `UPDATE public.commodity_execution_jobs SET status = 'ACKNOWLEDGED' WHERE id = $1`,
            [jobId],
          );
          await client.query(
            `UPDATE public.commodity_execution_jobs SET status = 'VALIDATING' WHERE id = $1`,
            [jobId],
          );
        }
        return { jobId, status: 'VALIDATING' };
      }

      if (phase === 'START') {
        if (job.status === 'EXECUTING') {
          return { jobId, status: 'EXECUTING', idempotentReplay: true };
        }
        if (job.status !== 'VALIDATING') {
          throw new AppError(
            409,
            'JOB_CAS_CLAIM_REJECTED',
            `Cannot claim job from status ${job.status} (expected VALIDATING).`,
          );
        }
        await client.query(
          `UPDATE public.commodity_execution_jobs SET status = 'EXECUTING' WHERE id = $1`,
          [jobId],
        );
        return { jobId, status: 'EXECUTING', idempotentReplay: false };
      }

      const targetStatus = input?.status ?? 'SUCCEEDED';
      await client.query(
        `UPDATE public.commodity_execution_jobs
            SET status = $2,
                result_summary = COALESCE($3::jsonb, result_summary),
                error_code = $4,
                safe_error_message = $5
          WHERE id = $1`,
        [
          jobId,
          targetStatus,
          input?.resultSummary ? JSON.stringify(input.resultSummary) : null,
          input?.errorCode ?? null,
          input?.safeErrorMessage ?? null,
        ],
      );
      return { jobId, status: targetStatus };
    });
  }
}
