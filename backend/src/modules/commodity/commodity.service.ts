import crypto from 'node:crypto';
import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withLookupBootstrapContext, withPrivilegedContext, withTenantContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import {
  type CommodityRiskPolicyPayload,
  type SignedCommodityRiskPolicy,
  sha256Hex,
  signCommodityRiskPolicy,
} from '../../security/crypto.ts';
import { enforceWallClockSubscriptionExpiryInsideTx } from '../entitlements/entitlement.service.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';

const FORBIDDEN_SECRET_KEY_REGEX =
  /(password|passwd|pwd|secret|private_key|totp|access_token|refresh_token|api_key|member_token|cqg_token|session_secret)/i;

export function assertZeroCommodityCredentialFields(payload: unknown): void {
  if (!payload || typeof payload !== 'object') return;
  const visit = (obj: unknown): void => {
    if (!obj || typeof obj !== 'object') return;
    if (Array.isArray(obj)) {
      for (const item of obj) visit(item);
      return;
    }
    for (const [k, v] of Object.entries(obj as Record<string, unknown>)) {
      if (FORBIDDEN_SECRET_KEY_REGEX.test(k)) {
        throw new AppError(
          400,
          'COMMODITY_SECRET_UPLOAD_FORBIDDEN',
          `Credential/secret field "${k}" is strictly forbidden on Cloud endpoints. Store broker secrets in the local Windows DPAPI vault only.`,
        );
      }
      visit(v);
    }
  };
  visit(payload);
}

export type CapitalTierCode =
  | 'TIER_1_NANO_UNDER_200M'
  | 'TIER_2_MICRO_MINI_200M_500M'
  | 'TIER_3_BESPOKE_OVER_500M';

export const CANONICAL_COMMODITY_JOB_TYPES = [
  'START_STRATEGY',
  'STOP_STRATEGY',
  'APPLY_POLICY',
  'KILL_SWITCH_STOP_NEW',
  'EMERGENCY_CLOSE_POSITIONS',
  'RECONCILE_BROKER_STATE',
] as const;

export type CommodityJobType = (typeof CANONICAL_COMMODITY_JOB_TYPES)[number];

const PROTECTIVE_COMMODITY_JOBS = new Set<CommodityJobType>([
  'STOP_STRATEGY',
  'KILL_SWITCH_STOP_NEW',
  'EMERGENCY_CLOSE_POSITIONS',
  'RECONCILE_BROKER_STATE',
]);

export async function classifyCapitalTierInsideTx(
  client: pg.PoolClient,
  equityVnd: bigint,
  previousTier?: CapitalTierCode | null,
): Promise<{
  tierCode: CapitalTierCode;
  tier1MaxEquityVnd: string;
  tier2MaxEquityVnd: string;
  hysteresisBufferVnd: string;
  allowedProductGroups: string[];
  maxMarginUtilizationPct: string;
  maxSingleContractMarginPct: string;
  enableDynamicNanoDownshift: boolean;
  requiresAdvisorApproval: boolean;
}> {
  const res = await client.query<{
    tier_code: CapitalTierCode;
    min_equity_vnd: string;
    max_equity_vnd: string | null;
    hysteresis_buffer_vnd: string;
    allowed_product_groups: string[];
    max_margin_utilization_pct: string;
    max_single_contract_margin_pct: string;
    enable_dynamic_nano_downshift: boolean;
    requires_advisor_approval: boolean;
  }>(
    `SELECT tier_code, min_equity_vnd, max_equity_vnd, hysteresis_buffer_vnd,
            allowed_product_groups, max_margin_utilization_pct,
            max_single_contract_margin_pct, enable_dynamic_nano_downshift,
            requires_advisor_approval
       FROM public.commodity_capital_tier_policies
      WHERE is_active = TRUE
      ORDER BY min_equity_vnd::numeric ASC`,
  );

  const t1 = res.rows.find((r) => r.tier_code === 'TIER_1_NANO_UNDER_200M');
  const t2 = res.rows.find((r) => r.tier_code === 'TIER_2_MICRO_MINI_200M_500M');
  const t3 = res.rows.find((r) => r.tier_code === 'TIER_3_BESPOKE_OVER_500M');

  const tier1Max = BigInt(t1?.max_equity_vnd ?? '199999999');
  const tier2Min = BigInt(t2?.min_equity_vnd ?? '200000000');
  const tier2Max = BigInt(t2?.max_equity_vnd ?? '500000000');
  const hysteresis = BigInt(t2?.hysteresis_buffer_vnd ?? '10000000');

  let chosen: CapitalTierCode;
  if (equityVnd > tier2Max) {
    chosen = 'TIER_3_BESPOKE_OVER_500M';
  } else if (equityVnd >= tier2Min) {
    if (
      previousTier === 'TIER_3_BESPOKE_OVER_500M' &&
      equityVnd >= tier2Max - BigInt(t3?.hysteresis_buffer_vnd ?? '15000000')
    ) {
      chosen = 'TIER_3_BESPOKE_OVER_500M';
    } else {
      chosen = 'TIER_2_MICRO_MINI_200M_500M';
    }
  } else {
    if (
      previousTier === 'TIER_2_MICRO_MINI_200M_500M' &&
      equityVnd >= tier2Min - hysteresis
    ) {
      chosen = 'TIER_2_MICRO_MINI_200M_500M';
    } else {
      chosen = 'TIER_1_NANO_UNDER_200M';
    }
  }

  const matched =
    res.rows.find((r) => r.tier_code === chosen) ?? {
      tier_code: chosen,
      min_equity_vnd: '0',
      max_equity_vnd: '199999999',
      hysteresis_buffer_vnd: '10000000',
      allowed_product_groups:
        chosen === 'TIER_1_NANO_UNDER_200M'
          ? ['SILVER_NANO']
          : chosen === 'TIER_2_MICRO_MINI_200M_500M'
            ? ['SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI']
            : ['SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI', 'SILVER_STD', 'BESPOKE_OTHER'],
      max_margin_utilization_pct: chosen === 'TIER_1_NANO_UNDER_200M' ? '25.00' : '40.00',
      max_single_contract_margin_pct: chosen === 'TIER_1_NANO_UNDER_200M' ? '25.00' : '35.00',
      enable_dynamic_nano_downshift: true,
      requires_advisor_approval: chosen === 'TIER_3_BESPOKE_OVER_500M',
    };

  return {
    tierCode: chosen,
    tier1MaxEquityVnd: (tier1Max + 1n).toString(),
    tier2MaxEquityVnd: tier2Max.toString(),
    hysteresisBufferVnd: matched.hysteresis_buffer_vnd,
    allowedProductGroups: matched.allowed_product_groups,
    maxMarginUtilizationPct: matched.max_margin_utilization_pct,
    maxSingleContractMarginPct: matched.max_single_contract_margin_pct,
    enableDynamicNanoDownshift: matched.enable_dynamic_nano_downshift,
    requiresAdvisorApproval: matched.requires_advisor_approval,
  };
}

export async function issueSignedCommodityRiskPolicyInsideTx(
  client: pg.PoolClient,
  userId: string,
  accountId: string,
): Promise<SignedCommodityRiskPolicy> {
  const accRes = await client.query<{
    id: string;
    account_mode: 'PAPER' | 'DEMO' | 'LIVE';
    assigned_capital_tier: CapitalTierCode;
    latest_equity_vnd: string;
    live_approved_at: Date | null;
  }>(
    `SELECT id, account_mode, assigned_capital_tier, latest_equity_vnd, live_approved_at
       FROM public.commodity_accounts
      WHERE id = $1 AND user_id = $2
      LIMIT 1`,
    [accountId, userId],
  );
  const acc = accRes.rows[0];
  if (!acc) {
    throw new AppError(404, 'COMMODITY_ACCOUNT_NOT_FOUND', 'Commodity account not found.');
  }

  const rpRes = await client.query<{
    version: number;
    risk_per_trade_pct: string;
    daily_loss_limit_pct: string;
    max_drawdown_pct: string;
    max_simultaneous_positions: number;
    max_exposure_per_instrument_pct: string;
    max_concurrent_orders: number;
    max_price_deviation_ticks: number;
    max_quote_age_ms: number;
    pre_fnd_cutoff_hours: number;
    dynamic_nano_downshift_enabled: boolean;
    kill_switch_latched: boolean;
  }>(
    `SELECT version, risk_per_trade_pct, daily_loss_limit_pct, max_drawdown_pct,
            max_simultaneous_positions, max_exposure_per_instrument_pct,
            max_concurrent_orders, max_price_deviation_ticks, max_quote_age_ms,
            pre_fnd_cutoff_hours, dynamic_nano_downshift_enabled, kill_switch_latched
       FROM public.commodity_risk_profiles
      WHERE account_id = $1 AND user_id = $2
      LIMIT 1`,
    [accountId, userId],
  );
  const rp = rpRes.rows[0];
  if (!rp) {
    throw new AppError(404, 'COMMODITY_RISK_PROFILE_NOT_FOUND', 'Commodity risk profile missing.');
  }

  const tierInfo = await classifyCapitalTierInsideTx(
    client,
    BigInt(acc.latest_equity_vnd || '0'),
    acc.assigned_capital_tier,
  );

  const advRes = await client.query<{
    profile_version: number;
    approved_symbols_json: string[];
    max_lots_per_symbol_json: Record<string, number>;
    status: string;
    customer_confirmed_at: Date | null;
    checksum_sha256: string;
  }>(
    `SELECT profile_version, approved_symbols_json, max_lots_per_symbol_json,
            status, customer_confirmed_at, checksum_sha256
       FROM public.commodity_advisory_profiles
      WHERE account_id = $1 AND user_id = $2
        AND status IN ('CONFIRMED_ACTIVE', 'AWAITING_CUSTOMER_CONFIRMATION')
      ORDER BY profile_version DESC
      LIMIT 1`,
    [accountId, userId],
  );
  const adv = advRes.rows[0] ?? null;

  const platformLiveGate =
    String(process.env.COMMODITY_LIVE_TRADING_APPROVED ?? '').toLowerCase() === 'true';
  const liveApproved = Boolean(
    acc.account_mode === 'LIVE' && acc.live_approved_at !== null && platformLiveGate,
  );

  const now = new Date();
  const expiresAt = new Date(now.getTime() + 15 * 60_000);

  const payload: CommodityRiskPolicyPayload = {
    policyId: uuidv7(),
    iss: 'apex-sniper-saas',
    userId,
    accountId: acc.id,
    policyVersion: rp.version,
    accountMode: acc.account_mode,
    liveTradingApproved: liveApproved,
    killSwitchLatched: rp.kill_switch_latched,
    assignedCapitalTier: tierInfo.tierCode,
    tierRules: {
      tier1MaxEquityVnd: tierInfo.tier1MaxEquityVnd,
      tier2MaxEquityVnd: tierInfo.tier2MaxEquityVnd,
      hysteresisBufferVnd: tierInfo.hysteresisBufferVnd,
      allowedProductGroups: tierInfo.allowedProductGroups,
      dynamicNanoDownshiftEnabled: Boolean(
        rp.dynamic_nano_downshift_enabled && tierInfo.enableDynamicNanoDownshift,
      ),
      maxSingleContractMarginPct: tierInfo.maxSingleContractMarginPct,
      requiresAdvisorApproval: tierInfo.requiresAdvisorApproval,
    },
    riskLimits: {
      riskPerTradePct: rp.risk_per_trade_pct,
      dailyLossLimitPct: rp.daily_loss_limit_pct,
      maxDrawdownPct: rp.max_drawdown_pct,
      maxSimultaneousPositions: Number(rp.max_simultaneous_positions),
      maxExposurePerInstrumentPct: rp.max_exposure_per_instrument_pct,
      maxConcurrentOrders: Number(rp.max_concurrent_orders),
      maxPriceDeviationTicks: Number(rp.max_price_deviation_ticks),
      maxQuoteAgeMs: Number(rp.max_quote_age_ms),
      preFndCutoffHours: Number(rp.pre_fnd_cutoff_hours),
    },
    advisoryMandate: adv
      ? {
          profileVersion: adv.profile_version,
          approvedSymbols: adv.approved_symbols_json,
          maxLotsPerSymbol: adv.max_lots_per_symbol_json,
          advisorApproved: true,
          customerConfirmed: adv.status === 'CONFIRMED_ACTIVE' && adv.customer_confirmed_at !== null,
          customerConfirmedAt: adv.customer_confirmed_at
            ? adv.customer_confirmed_at.toISOString()
            : null,
          checksumSha256: adv.checksum_sha256,
        }
      : null,
    issuedAt: now.toISOString(),
    expiresAt: expiresAt.toISOString(),
  };

  return signCommodityRiskPolicy(payload);
}

export class CommodityService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  public async getPublicCatalog() {
    return withLookupBootstrapContext(this.pool, async ({ client }) => {
      const brokers = await client.query(
        `SELECT id, provider_code, name, connector_type, capabilities_json, status, config_version
           FROM public.commodity_brokers
          ORDER BY provider_code ASC`,
      );
      const instruments = await client.query(
        `SELECT i.id, i.provider_instrument_id, i.symbol, i.contract_month_code, i.name,
                i.exchange, i.category, i.product_group, i.settlement_type, i.status,
                s.version AS spec_version, s.expiry, s.first_notice_date, s.mandatory_close_at,
                s.tick_size, s.tick_value, s.contract_size, s.unit_label, s.currency,
                s.initial_margin_exchange, s.mxv_margin_multiplier,
                s.effective_initial_margin_vnd, s.maintenance_margin_vnd, s.fee_per_lot_vnd
           FROM public.commodity_instruments i
           LEFT JOIN public.commodity_contract_specs s
                  ON s.instrument_id = i.id AND s.is_current = TRUE
          ORDER BY i.product_group ASC, i.symbol ASC`,
      );
      const tiers = await client.query(
        `SELECT tier_code, display_name, policy_version, min_equity_vnd, max_equity_vnd,
                hysteresis_buffer_vnd, allowed_product_groups, max_margin_utilization_pct,
                max_single_contract_margin_pct, enable_dynamic_nano_downshift,
                requires_advisor_approval
           FROM public.commodity_capital_tier_policies
          WHERE is_active = TRUE
          ORDER BY min_equity_vnd::numeric ASC`,
      );
      const strategies = await client.query(
        `SELECT st.id, st.code, st.name, st.target_product_group, st.status,
                sv.id AS latest_version_id, sv.version, sv.config_json, sv.checksum
           FROM public.commodity_strategies st
           LEFT JOIN public.commodity_strategy_versions sv ON sv.strategy_id = st.id
          WHERE st.owner_id IS NULL
          ORDER BY st.code ASC, sv.version DESC`,
      );
      const aiModels = await client.query(
        `SELECT m.id, m.model_name, m.version, m.model_scope, m.artifact_sha256,
                m.status, m.evaluation_status, e.metrics AS latest_evaluation_metrics
           FROM public.commodity_ai_models m
           LEFT JOIN public.commodity_model_evaluations e ON e.model_id = m.id
          ORDER BY m.created_at DESC`,
      );

      return {
        liveTradingPlatformGateOpen:
          String(process.env.COMMODITY_LIVE_TRADING_APPROVED ?? '').toLowerCase() === 'true',
        brokers: brokers.rows,
        instruments: instruments.rows,
        capitalTiers: tiers.rows,
        strategies: strategies.rows,
        aiModels: aiModels.rows,
      };
    });
  }

  public async getTenantOverview(userId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

      const accounts = await client.query(
        `SELECT a.*, c.member_code, c.auth_mode, b.provider_code, b.name AS broker_name,
                rp.version AS risk_policy_version, rp.risk_per_trade_pct,
                rp.daily_loss_limit_pct, rp.max_drawdown_pct,
                rp.max_simultaneous_positions, rp.max_exposure_per_instrument_pct,
                rp.max_concurrent_orders, rp.dynamic_nano_downshift_enabled,
                rp.kill_switch_latched, rp.pre_fnd_cutoff_hours
           FROM public.commodity_accounts a
           JOIN public.commodity_broker_connections c ON c.id = a.connection_id
           JOIN public.commodity_brokers b ON b.id = c.broker_id
           LEFT JOIN public.commodity_risk_profiles rp ON rp.account_id = a.id
          WHERE a.user_id = $1
          ORDER BY a.created_at DESC`,
        [userId],
      );

      const advisories = await client.query(
        `SELECT id, account_id, advisor_user_id, profile_version,
                approved_symbols_json, max_lots_per_symbol_json,
                advisor_notes, checksum_sha256, status, customer_confirmed_at, created_at
           FROM public.commodity_advisory_profiles
          WHERE user_id = $1
          ORDER BY created_at DESC`,
        [userId],
      );

      const orders = await client.query(
        `SELECT o.id, o.account_id, i.symbol, i.contract_month_code, i.product_group,
                o.client_order_id, o.external_order_id, o.side, o.type, o.qty,
                o.filled_qty, o.price, o.status, o.reconciliation_required,
                o.reject_reason, o.created_at
           FROM public.commodity_orders o
           JOIN public.commodity_instruments i ON i.id = o.instrument_id
          WHERE o.user_id = $1
          ORDER BY o.created_at DESC
          LIMIT 50`,
        [userId],
      );

      const positions = await client.query(
        `SELECT p.id, p.account_id, i.symbol, i.contract_month_code, i.product_group,
                p.side, p.qty, p.avg_price, p.unrealized_pnl_vnd, p.updated_at,
                s.mandatory_close_at
           FROM public.commodity_positions p
           JOIN public.commodity_instruments i ON i.id = p.instrument_id
           LEFT JOIN public.commodity_contract_specs s ON s.instrument_id = i.id AND s.is_current = TRUE
          WHERE p.user_id = $1 AND p.qty > 0
          ORDER BY p.updated_at DESC`,
        [userId],
      );

      const agents = await client.query(
        `SELECT id, device_id, agent_instance_key, agent_version, connector_code,
                paper_mode_only, status, broker_connected, last_heartbeat_at
           FROM public.commodity_agents
          WHERE user_id = $1
          ORDER BY created_at DESC`,
        [userId],
      );

      return {
        accounts: accounts.rows,
        advisoryProfiles: advisories.rows,
        orders: orders.rows,
        positions: positions.rows,
        agents: agents.rows,
      };
    });
  }

  public async registerCommodityAccount(
    userId: string,
    input: {
      providerCode?: string;
      memberCode?: string;
      externalAccountId: string;
      accountMode?: 'PAPER' | 'DEMO' | 'LIVE';
      currency?: 'VND' | 'USD';
      fxRateUsdVnd?: number;
      initialEquityVnd: number;
      localVaultSecretRef?: string;
    },
    meta: RequestMeta,
  ) {
    assertZeroCommodityCredentialFields(input);

    const mode = input.accountMode ?? 'PAPER';
    const platformLiveGate =
      String(process.env.COMMODITY_LIVE_TRADING_APPROVED ?? '').toLowerCase() === 'true';
    if (mode === 'LIVE' && !platformLiveGate) {
      throw new AppError(
        403,
        'COMMODITY_LIVE_GATE_BLOCKED',
        'Live MXV production routing is currently gated (Compliance Gates A–D pending). Use PAPER or DEMO mode.',
      );
    }

    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);
      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [userId]);

      const entRes = await client.query<{
        can_execute_new_trades: boolean;
        compiled_features: Record<string, unknown>;
      }>(
        `SELECT can_execute_new_trades, compiled_features
           FROM public.subscription_entitlement_snapshots
          WHERE user_id = $1 AND is_current = TRUE
          LIMIT 1`,
        [userId],
      );
      const ent = entRes.rows[0];
      if (!ent || !ent.can_execute_new_trades) {
        throw new AppError(
          403,
          'ENTITLEMENT_DENIED',
          'Active subscription required to provision Commodity trading accounts.',
        );
      }

      const cf = ent.compiled_features ?? {};
      const maxAccounts = Number(cf.commodity_max_accounts ?? 2) || 2;
      const countRes = await client.query<{ cnt: string }>(
        `SELECT COUNT(*)::text AS cnt FROM public.commodity_accounts WHERE user_id = $1 AND status = 'ACTIVE'`,
        [userId],
      );
      if (Number(countRes.rows[0]?.cnt ?? '0') >= maxAccounts) {
        throw new AppError(
          409,
          'COMMODITY_ACCOUNT_QUOTA_EXCEEDED',
          `Maximum active Commodity accounts (${maxAccounts}) reached for your current plan.`,
        );
      }

      const providerCode = (input.providerCode ?? 'PAPER_SIM').toUpperCase();
      const brokerRes = await client.query<{ id: string; status: string }>(
        `SELECT id, status FROM public.commodity_brokers WHERE provider_code = $1 LIMIT 1`,
        [providerCode],
      );
      const broker = brokerRes.rows[0];
      if (!broker) {
        throw new AppError(404, 'COMMODITY_BROKER_NOT_FOUND', `Unknown broker provider ${providerCode}.`);
      }

      if (mode !== 'PAPER' && broker.status === 'PAPER_ONLY') {
        throw new AppError(
          403,
          'BROKER_CONNECTOR_GATED_PAPER_ONLY',
          `Connector ${providerCode} is currently gated to PAPER_ONLY until MXV Member & API conformance gates are verified.`,
        );
      }

      const equityVndBig = BigInt(Math.max(0, Math.round(input.initialEquityVnd)));
      const fxRate = input.fxRateUsdVnd && input.fxRateUsdVnd > 0 ? input.fxRateUsdVnd : 25850;
      const currency = input.currency ?? 'VND';
      const balanceNative =
        currency === 'VND' ? Number(equityVndBig) : Number(equityVndBig) / fxRate;

      const tierInfo = await classifyCapitalTierInsideTx(client, equityVndBig, null);

      const connId = uuidv7();
      await client.query(
        `INSERT INTO public.commodity_broker_connections (
           id, user_id, broker_id, auth_mode, status, member_code, local_vault_secret_ref
         )
         VALUES ($1, $2, $3, 'LOCAL_DPAPI_VAULT', 'ACTIVE', $4, $5)`,
        [
          connId,
          userId,
          broker.id,
          input.memberCode?.trim() || null,
          input.localVaultSecretRef?.trim() || 'dpapi://local/commodity_default',
        ],
      );

      const accountId = uuidv7();
      await client.query(
        `INSERT INTO public.commodity_accounts (
           id, user_id, connection_id, external_account_id, account_mode,
           currency, fx_rate_usd_vnd, latest_balance, latest_equity,
           latest_equity_vnd, margin_used, margin_available,
           assigned_capital_tier, auto_trade_enabled, status, last_synced_at
         )
         VALUES (
           $1, $2, $3, $4, $5,
           $6, $7, $8, $8,
           $9, '0.00', $8,
           $10, FALSE, 'ACTIVE', NOW()
         )`,
        [
          accountId,
          userId,
          connId,
          input.externalAccountId.trim(),
          mode,
          currency,
          fxRate.toFixed(2),
          balanceNative.toFixed(2),
          equityVndBig.toString(),
          tierInfo.tierCode,
        ],
      );

      await client.query(
        `INSERT INTO public.commodity_risk_profiles (
           id, user_id, account_id, version, risk_per_trade_pct,
           daily_loss_limit_pct, max_drawdown_pct, max_simultaneous_positions,
           max_exposure_per_instrument_pct, max_concurrent_orders,
           dynamic_nano_downshift_enabled, kill_switch_latched
         )
         VALUES ($1, $2, $3, 1, '0.50', '2.00', '5.00', 3, '30.00', 5, TRUE, FALSE)`,
        [uuidv7(), userId, accountId],
      );

      const signedPolicy = await issueSignedCommodityRiskPolicyInsideTx(client, userId, accountId);

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'COMMODITY_ACCOUNT_REGISTERED',
        targetType: 'commodity_account',
        targetId: accountId,
        afterState: {
          providerCode,
          externalAccountId: input.externalAccountId.trim(),
          accountMode: mode,
          equityVnd: equityVndBig.toString(),
          assignedCapitalTier: tierInfo.tierCode,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        accountId,
        connectionId: connId,
        accountMode: mode,
        equityVnd: equityVndBig.toString(),
        assignedCapitalTier: tierInfo.tierCode,
        signedRiskPolicy: signedPolicy,
      };
    });
  }

  public async updateRiskProfile(
    userId: string,
    accountId: string,
    input: {
      riskPerTradePct?: number;
      dailyLossLimitPct?: number;
      maxDrawdownPct?: number;
      maxSimultaneousPositions?: number;
      dynamicNanoDownshiftEnabled?: boolean;
    },
    meta: RequestMeta,
  ) {
    assertZeroCommodityCredentialFields(input);

    return withTenantContext(this.pool, userId, async ({ client }) => {
      const existing = await client.query<{ id: string; version: number }>(
        `SELECT id, version FROM public.commodity_risk_profiles
          WHERE account_id = $1 AND user_id = $2
          FOR UPDATE`,
        [accountId, userId],
      );
      if (existing.rowCount === 0) {
        throw new AppError(404, 'COMMODITY_ACCOUNT_NOT_FOUND', 'Commodity account not found.');
      }

      const nextVer = existing.rows[0]!.version + 1;
      await client.query(
        `UPDATE public.commodity_risk_profiles
            SET version = $3,
                risk_per_trade_pct = COALESCE($4, risk_per_trade_pct),
                daily_loss_limit_pct = COALESCE($5, daily_loss_limit_pct),
                max_drawdown_pct = COALESCE($6, max_drawdown_pct),
                max_simultaneous_positions = COALESCE($7, max_simultaneous_positions),
                dynamic_nano_downshift_enabled = COALESCE($8, dynamic_nano_downshift_enabled)
          WHERE account_id = $1 AND user_id = $2`,
        [
          accountId,
          userId,
          nextVer,
          input.riskPerTradePct !== undefined ? input.riskPerTradePct.toFixed(2) : null,
          input.dailyLossLimitPct !== undefined ? input.dailyLossLimitPct.toFixed(2) : null,
          input.maxDrawdownPct !== undefined ? input.maxDrawdownPct.toFixed(2) : null,
          input.maxSimultaneousPositions ?? null,
          input.dynamicNanoDownshiftEnabled ?? null,
        ],
      );

      const signedPolicy = await issueSignedCommodityRiskPolicyInsideTx(client, userId, accountId);

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'COMMODITY_RISK_PROFILE_UPDATED',
        targetType: 'commodity_account',
        targetId: accountId,
        afterState: { policyVersion: nextVer, ...input },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { policyVersion: nextVer, signedRiskPolicy: signedPolicy };
    });
  }

  /**
   * Evaluates Silver & Capital-Tier order suitability (<200M SI5CO Nano only;
   * 200-500M SIL Micro / XC,XB Mini Ags + Dynamic Nano Down-Shift when SIL margin > 35%;
   * >500M Signed & Confirmed Bespoke Advisory Mandate).
   */
  public async simulateOrderRouting(
    userId: string,
    accountId: string,
    input: {
      symbol: string;
      requestedQty: number;
      asOfIso?: string;
    },
  ) {
    if (!Number.isInteger(input.requestedQty) || input.requestedQty < 1) {
      return {
        allowed: false,
        decisionCode: 'INVALID_CONTRACT_LOT_INTEGER',
        reason: 'Futures orders require positive integer contract quantities (qty >= 1).',
      };
    }

    return withTenantContext(this.pool, userId, async ({ client }) => {
      const signedPolicy = await issueSignedCommodityRiskPolicyInsideTx(client, userId, accountId);
      const pol = signedPolicy.payload;

      if (pol.killSwitchLatched) {
        return {
          allowed: false,
          decisionCode: 'KILL_SWITCH_LATCHED',
          reason: 'Kill-Switch is latched on this Commodity account.',
        };
      }

      const accRes = await client.query<{ latest_equity_vnd: string }>(
        `SELECT latest_equity_vnd FROM public.commodity_accounts WHERE id = $1 AND user_id = $2`,
        [accountId, userId],
      );
      const equityVnd = BigInt(accRes.rows[0]?.latest_equity_vnd ?? '0');

      const instRes = await client.query<{
        id: string;
        symbol: string;
        contract_month_code: string;
        product_group: string;
        settlement_type: string;
        effective_initial_margin_vnd: string;
        mandatory_close_at: Date | null;
      }>(
        `SELECT i.id, i.symbol, i.contract_month_code, i.product_group, i.settlement_type,
                s.effective_initial_margin_vnd, s.mandatory_close_at
           FROM public.commodity_instruments i
           JOIN public.commodity_contract_specs s ON s.instrument_id = i.id AND s.is_current = TRUE
          WHERE upper(i.symbol) = upper($1) OR upper(i.contract_month_code) = upper($1)
          LIMIT 1`,
        [input.symbol.trim()],
      );
      const inst = instRes.rows[0];
      if (!inst) {
        throw new AppError(404, 'INSTRUMENT_NOT_FOUND', `Instrument ${input.symbol} not found.`);
      }

      const asOfMs = input.asOfIso ? new Date(input.asOfIso).getTime() : Date.now();
      const cutoffHoursMs = pol.riskLimits.preFndCutoffHours * 3_600_000;
      const inPreFndCutoff =
        inst.mandatory_close_at !== null &&
        asOfMs >= inst.mandatory_close_at.getTime() - cutoffHoursMs;

      // Tier 3 (> 500M VND): Strictly governed by Advisor-authored & Customer-confirmed Bespoke Mandate
      if (pol.assignedCapitalTier === 'TIER_3_BESPOKE_OVER_500M') {
        if (!pol.advisoryMandate || !pol.advisoryMandate.customerConfirmed) {
          return {
            allowed: false,
            assignedCapitalTier: pol.assignedCapitalTier,
            decisionCode: 'BESPOKE_ADVISORY_CONFIRMATION_REQUIRED',
            reason:
              'Accounts > 500,000,000 VND require an Advisor-configured and Customer-confirmed Bespoke Portfolio Mandate.',
          };
        }
        const symUpper = inst.symbol.toUpperCase();
        const approvedUpper = pol.advisoryMandate.approvedSymbols.map((s) => s.toUpperCase());
        if (!approvedUpper.includes(symUpper)) {
          return {
            allowed: false,
            assignedCapitalTier: pol.assignedCapitalTier,
            decisionCode: 'SYMBOL_NOT_IN_ADVISORY_MANDATE',
            reason: `Instrument ${inst.symbol} is not in your confirmed Tier-3 Bespoke Advisory portfolio.`,
          };
        }
        const maxLots = pol.advisoryMandate.maxLotsPerSymbol[symUpper] ?? 0;
        if (input.requestedQty > maxLots) {
          return {
            allowed: false,
            assignedCapitalTier: pol.assignedCapitalTier,
            decisionCode: 'ADVISORY_MANDATE_LOT_CAP_EXCEEDED',
            reason: `Requested ${input.requestedQty} lots exceeds Bespoke Mandate cap (${maxLots} lots) for ${inst.symbol}.`,
          };
        }
      } else {
        // Tier 1 (< 200M) and Tier 2 (200-500M) Product Group Suitability Enforcement
        if (!pol.tierRules.allowedProductGroups.includes(inst.product_group)) {
          return {
            allowed: false,
            assignedCapitalTier: pol.assignedCapitalTier,
            decisionCode: 'CAPITAL_TIER_INSTRUMENT_FORBIDDEN',
            reason:
              pol.assignedCapitalTier === 'TIER_1_NANO_UNDER_200M'
                ? `Account equity < 200,000,000 VND is restricted exclusively to Silver Nano (SI5CO - 100 oz). ${inst.symbol} (${inst.product_group}) is blocked.`
                : `Instrument ${inst.symbol} (${inst.product_group}) is not permitted in ${pol.assignedCapitalTier}.`,
          };
        }
      }

      const unitMarginVnd = BigInt(inst.effective_initial_margin_vnd);
      const totalMarginVnd = unitMarginVnd * BigInt(input.requestedQty);
      const maxSingleMarginBps = BigInt(
        Math.round(Number(pol.tierRules.maxSingleContractMarginPct) * 100),
      );
      const marginExceedsSingleCap =
        equityVnd <= 0n || totalMarginVnd * 10_000n > equityVnd * maxSingleMarginBps;

      // Dynamic Silver Nano Down-Shift for Tier 2 (200-500M VND) when SIL margin concentration > 35% or SIL hits Pre-FND!
      if (
        inst.product_group === 'SILVER_MICRO' &&
        (marginExceedsSingleCap || inPreFndCutoff) &&
        pol.tierRules.dynamicNanoDownshiftEnabled
      ) {
        const nanoRes = await client.query<{
          symbol: string;
          contract_month_code: string;
          effective_initial_margin_vnd: string;
          mandatory_close_at: Date | null;
        }>(
          `SELECT i.symbol, i.contract_month_code, s.effective_initial_margin_vnd, s.mandatory_close_at
             FROM public.commodity_instruments i
             JOIN public.commodity_contract_specs s ON s.instrument_id = i.id AND s.is_current = TRUE
            WHERE i.product_group = 'SILVER_NANO' AND i.status = 'ACTIVE'
            LIMIT 1`,
        );
        const nano = nanoRes.rows[0];
        if (nano) {
          const nanoMargin = BigInt(nano.effective_initial_margin_vnd);
          const maxSafeBudgetVnd = (equityVnd * maxSingleMarginBps) / 10_000n;
          const maxAffordableNanoLots =
            nanoMargin > 0n ? Number(maxSafeBudgetVnd / nanoMargin) : 0;
          const downshiftedLots = Math.min(5, Math.max(1, Math.min(maxAffordableNanoLots, input.requestedQty * 3)));

          if (maxAffordableNanoLots >= 1) {
            return {
              allowed: true,
              action: 'DOWNSHIFTED_TO_SILVER_NANO',
              assignedCapitalTier: pol.assignedCapitalTier,
              originalSymbol: inst.symbol,
              routedSymbol: nano.symbol,
              routedContractMonthCode: nano.contract_month_code,
              routedQty: downshiftedLots,
              projectedInitialMarginVnd: (nanoMargin * BigInt(downshiftedLots)).toString(),
              reason: inPreFndCutoff
                ? `COMEX ${inst.contract_month_code} is within Pre-FND cutoff; down-shifted to cash-settled Silver Nano ${nano.contract_month_code} (${downshiftedLots} lots).`
                : `1 lot SIL margin (${unitMarginVnd.toString()} VND) exceeds ${pol.tierRules.maxSingleContractMarginPct}% equity safety cap; automatically down-shifted to ${downshiftedLots} lots Silver Nano (${nano.contract_month_code}).`,
            };
          }
        }
      }

      if (inPreFndCutoff) {
        return {
          allowed: false,
          assignedCapitalTier: pol.assignedCapitalTier,
          decisionCode: 'PRE_FND_MANDATORY_CUTOFF_BLOCKED',
          reason: `Contract ${inst.contract_month_code} is inside the ${pol.riskLimits.preFndCutoffHours}h Pre-FND mandatory liquidation window.`,
        };
      }

      if (marginExceedsSingleCap) {
        return {
          allowed: false,
          assignedCapitalTier: pol.assignedCapitalTier,
          decisionCode: 'MARGIN_UTILIZATION_CAP_EXCEEDED',
          reason: `Required MXV 120% initial margin (${totalMarginVnd.toString()} VND) exceeds ${pol.tierRules.maxSingleContractMarginPct}% safety ceiling of account equity (${equityVnd.toString()} VND).`,
        };
      }

      return {
        allowed: true,
        action: 'DIRECT_ROUTING_APPROVED',
        assignedCapitalTier: pol.assignedCapitalTier,
        routedSymbol: inst.symbol,
        routedContractMonthCode: inst.contract_month_code,
        routedQty: input.requestedQty,
        projectedInitialMarginVnd: totalMarginVnd.toString(),
      };
    });
  }

  public async confirmBespokeAdvisoryProfile(
    userId: string,
    accountId: string,
    profileId: string,
    meta: RequestMeta,
  ) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{
        id: string;
        profile_version: number;
        checksum_sha256: string;
        status: string;
      }>(
        `SELECT id, profile_version, checksum_sha256, status
           FROM public.commodity_advisory_profiles
          WHERE id = $1 AND account_id = $2 AND user_id = $3
          FOR UPDATE`,
        [profileId, accountId, userId],
      );
      const adv = res.rows[0];
      if (!adv) {
        throw new AppError(404, 'ADVISORY_PROFILE_NOT_FOUND', 'Advisory profile not found.');
      }

      await client.query(
        `UPDATE public.commodity_advisory_profiles
            SET status = 'SUPERSEDED'
          WHERE account_id = $1 AND user_id = $2 AND id <> $3 AND status = 'CONFIRMED_ACTIVE'`,
        [accountId, userId, profileId],
      );

      await client.query(
        `UPDATE public.commodity_advisory_profiles
            SET status = 'CONFIRMED_ACTIVE',
                customer_confirmed_at = COALESCE(customer_confirmed_at, NOW())
          WHERE id = $1`,
        [profileId],
      );

      const signedPolicy = await issueSignedCommodityRiskPolicyInsideTx(client, userId, accountId);

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'COMMODITY_BESPOKE_ADVISORY_CONFIRMED',
        targetType: 'commodity_advisory_profile',
        targetId: profileId,
        afterState: {
          accountId,
          profileVersion: adv.profile_version,
          checksumSha256: adv.checksum_sha256,
          status: 'CONFIRMED_ACTIVE',
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        profileId,
        status: 'CONFIRMED_ACTIVE',
        signedRiskPolicy: signedPolicy,
      };
    });
  }

  public async triggerKillSwitch(
    userId: string,
    accountId: string,
    input: { latched: boolean; emergencyClose?: boolean; reason?: string },
    meta: RequestMeta,
  ) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const accRes = await client.query<{
        id: string;
        commodity_agent_id: string | null;
      }>(
        `SELECT id, commodity_agent_id FROM public.commodity_accounts
          WHERE id = $1 AND user_id = $2 FOR UPDATE`,
        [accountId, userId],
      );
      const acc = accRes.rows[0];
      if (!acc) {
        throw new AppError(404, 'COMMODITY_ACCOUNT_NOT_FOUND', 'Commodity account not found.');
      }

      await client.query(
        `UPDATE public.commodity_risk_profiles
            SET kill_switch_latched = $3,
                version = version + 1
          WHERE account_id = $1 AND user_id = $2`,
        [accountId, userId, input.latched],
      );

      if (input.latched) {
        await client.query(
          `UPDATE public.commodity_accounts SET auto_trade_enabled = FALSE WHERE id = $1 AND user_id = $2`,
          [accountId, userId],
        );
      }

      let dispatchedJobId: string | null = null;
      if (input.latched && acc.commodity_agent_id) {
        const agRes = await client.query<{ device_id: string }>(
          `SELECT device_id FROM public.commodity_agents WHERE id = $1 AND user_id = $2`,
          [acc.commodity_agent_id, userId],
        );
        if (agRes.rows[0]) {
          dispatchedJobId = uuidv7();
          const jobType: CommodityJobType = input.emergencyClose
            ? 'EMERGENCY_CLOSE_POSITIONS'
            : 'KILL_SWITCH_STOP_NEW';
          await client.query(
            `INSERT INTO public.commodity_execution_jobs (
               id, user_id, commodity_agent_id, device_id, account_id,
               idempotency_key, job_type, payload, status, expires_at
             )
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, 'QUEUED', NOW() + INTERVAL '15 minutes')`,
            [
              dispatchedJobId,
              userId,
              acc.commodity_agent_id,
              agRes.rows[0].device_id,
              accountId,
              `ks:${accountId}:${dispatchedJobId}`,
              jobType,
              JSON.stringify({ reason: input.reason ?? 'CUSTOMER_KILL_SWITCH' }),
            ],
          );
        }
      }

      const signedPolicy = await issueSignedCommodityRiskPolicyInsideTx(client, userId, accountId);

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: input.latched ? 'COMMODITY_KILL_SWITCH_LATCHED' : 'COMMODITY_KILL_SWITCH_UNLATCHED',
        targetType: 'commodity_account',
        targetId: accountId,
        reason: input.reason ?? 'Customer Kill-Switch toggle',
        afterState: { killSwitchLatched: input.latched, dispatchedJobId },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        accountId,
        killSwitchLatched: input.latched,
        dispatchedJobId,
        signedRiskPolicy: signedPolicy,
      };
    });
  }

  public async submitControlJob(
    userId: string,
    input: {
      accountId: string;
      jobType: CommodityJobType;
      idempotencyKey: string;
      payload?: Record<string, unknown>;
    },
    meta: RequestMeta,
  ) {
    assertZeroCommodityCredentialFields(input.payload);
    if (!CANONICAL_COMMODITY_JOB_TYPES.includes(input.jobType)) {
      throw new AppError(400, 'INVALID_COMMODITY_JOB_TYPE', `Unsupported jobType ${input.jobType}.`);
    }

    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);
      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [userId]);

      const existing = await client.query<{
        id: string;
        account_id: string;
        job_type: string;
        status: string;
      }>(
        `SELECT id, account_id, job_type, status
           FROM public.commodity_execution_jobs
          WHERE user_id = $1 AND idempotency_key = $2
          LIMIT 1`,
        [userId, input.idempotencyKey],
      );
      if (existing.rows[0]) {
        const ej = existing.rows[0];
        if (ej.account_id !== input.accountId || ej.job_type !== input.jobType) {
          throw new AppError(
            409,
            'IDEMPOTENCY_KEY_PAYLOAD_MISMATCH',
            'Idempotency key already used with different Commodity account or jobType.',
          );
        }
        return {
          idempotentReplay: true,
          jobId: ej.id,
          status: ej.status,
        };
      }

      const accRes = await client.query<{
        id: string;
        commodity_agent_id: string | null;
        status: string;
      }>(
        `SELECT id, commodity_agent_id, status
           FROM public.commodity_accounts
          WHERE id = $1 AND user_id = $2`,
        [input.accountId, userId],
      );
      const acc = accRes.rows[0];
      if (!acc) {
        throw new AppError(404, 'COMMODITY_ACCOUNT_NOT_FOUND', 'Commodity account not found.');
      }
      if (!acc.commodity_agent_id) {
        throw new AppError(
          422,
          'COMMODITY_AGENT_NOT_ENROLLED',
          'Enroll and connect your Windows Commodity Agent before dispatching remote jobs.',
        );
      }

      if (!PROTECTIVE_COMMODITY_JOBS.has(input.jobType)) {
        const entRes = await client.query<{ can_execute_new_trades: boolean }>(
          `SELECT can_execute_new_trades FROM public.subscription_entitlement_snapshots
            WHERE user_id = $1 AND is_current = TRUE LIMIT 1`,
          [userId],
        );
        if (!entRes.rows[0]?.can_execute_new_trades) {
          throw new AppError(
            403,
            'SUBSCRIPTION_EXPIRED_PROTECTIVE_ONLY',
            'Subscription is expired/restricted; only protective stop/close/reconcile jobs are permitted.',
          );
        }
      }

      const agRes = await client.query<{ device_id: string }>(
        `SELECT device_id FROM public.commodity_agents WHERE id = $1 AND user_id = $2`,
        [acc.commodity_agent_id, userId],
      );
      const jobId = uuidv7();
      await client.query(
        `INSERT INTO public.commodity_execution_jobs (
           id, user_id, commodity_agent_id, device_id, account_id,
           idempotency_key, job_type, payload, status, expires_at
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, 'QUEUED', NOW() + INTERVAL '15 minutes')`,
        [
          jobId,
          userId,
          acc.commodity_agent_id,
          agRes.rows[0]!.device_id,
          input.accountId,
          input.idempotencyKey,
          input.jobType,
          JSON.stringify(input.payload ?? {}),
        ],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'COMMODITY_CONTROL_JOB_QUEUED',
        targetType: 'commodity_execution_job',
        targetId: jobId,
        afterState: { accountId: input.accountId, jobType: input.jobType },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { idempotentReplay: false, jobId, status: 'QUEUED' };
    });
  }

  public async publishAdminBespokeAdvisoryProfile(
    adminUserId: string,
    adminRole: 'ADMIN' | 'SUPER_ADMIN',
    input: {
      targetUserId: string;
      accountId: string;
      approvedSymbols: string[];
      maxLotsPerSymbol: Record<string, number>;
      advisorNotes: string;
      justification: string;
    },
    meta: RequestMeta,
  ) {
    assertZeroCommodityCredentialFields(input);

    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const accRes = await client.query<{ id: string; user_id: string }>(
        `SELECT id, user_id FROM public.commodity_accounts WHERE id = $1 AND user_id = $2 FOR UPDATE`,
        [input.accountId, input.targetUserId],
      );
      if (accRes.rowCount === 0) {
        throw new AppError(404, 'COMMODITY_ACCOUNT_NOT_FOUND', 'Target Commodity account not found.');
      }

      const verRes = await client.query<{ max_ver: number }>(
        `SELECT COALESCE(MAX(profile_version), 0)::int AS max_ver
           FROM public.commodity_advisory_profiles
          WHERE account_id = $1`,
        [input.accountId],
      );
      const nextVer = (verRes.rows[0]?.max_ver ?? 0) + 1;
      const normalizedSymbols = input.approvedSymbols.map((s) => s.trim().toUpperCase());
      const normalizedLots: Record<string, number> = {};
      for (const [k, v] of Object.entries(input.maxLotsPerSymbol)) {
        normalizedLots[k.trim().toUpperCase()] = Math.max(1, Math.floor(Number(v)));
      }

      const canonicalPayload = JSON.stringify({
        accountId: input.accountId,
        profileVersion: nextVer,
        approvedSymbols: normalizedSymbols,
        maxLotsPerSymbol: normalizedLots,
      });
      const checksum = sha256Hex(canonicalPayload);
      const profileId = uuidv7();

      await client.query(
        `INSERT INTO public.commodity_advisory_profiles (
           id, user_id, account_id, advisor_user_id, profile_version,
           approved_symbols_json, max_lots_per_symbol_json, advisor_notes,
           checksum_sha256, status
         )
         VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9, 'AWAITING_CUSTOMER_CONFIRMATION')`,
        [
          profileId,
          input.targetUserId,
          input.accountId,
          adminUserId,
          nextVer,
          JSON.stringify(normalizedSymbols),
          JSON.stringify(normalizedLots),
          input.advisorNotes.trim(),
          checksum,
        ],
      );

      const auditRow = await appendAuditLog(client, {
        actorUserId: adminUserId,
        actorRole: adminRole,
        tenantUserId: input.targetUserId,
        action: 'ADMIN_COMMODITY_ADVISORY_PUBLISHED',
        targetType: 'commodity_advisory_profile',
        targetId: profileId,
        reason: input.justification,
        afterState: {
          accountId: input.accountId,
          profileVersion: nextVer,
          approvedSymbols: normalizedSymbols,
          maxLotsPerSymbol: normalizedLots,
          checksumSha256: checksum,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role, target_user_id,
           action_category, action_code, target_entity, target_entity_id, justification
         )
         VALUES ($1, $2, $3, $4, $5, 'COMMODITY_ADVISORY', 'PUBLISH_BESPOKE_PORTFOLIO', 'commodity_advisory_profile', $6, $7)`,
        [
          uuidv7(),
          auditRow.id,
          adminUserId,
          adminRole,
          input.targetUserId,
          profileId,
          input.justification,
        ],
      );

      return {
        profileId,
        profileVersion: nextVer,
        checksumSha256: checksum,
        status: 'AWAITING_CUSTOMER_CONFIRMATION',
      };
    });
  }

  public async getAdminCommodityOverview(
    adminUserId: string,
    adminRole: 'ADMIN' | 'SUPER_ADMIN',
  ) {
    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const tierStats = await client.query<{ assigned_capital_tier: string; cnt: number }>(
        `SELECT assigned_capital_tier, COUNT(*)::int AS cnt
           FROM public.commodity_accounts
          GROUP BY assigned_capital_tier`,
      );
      const accounts = await client.query(
        `SELECT a.id, a.user_id, u.email, a.external_account_id, a.account_mode,
                a.latest_equity_vnd, a.assigned_capital_tier, a.status,
                rp.kill_switch_latched
           FROM public.commodity_accounts a
           JOIN public.users u ON u.id = a.user_id
           LEFT JOIN public.commodity_risk_profiles rp ON rp.account_id = a.id
          ORDER BY a.latest_equity_vnd::numeric DESC
          LIMIT 50`,
      );
      const unknownOrders = await client.query(
        `SELECT id, user_id, account_id, client_order_id, status, reconciliation_required, created_at
           FROM public.commodity_orders
          WHERE reconciliation_required = TRUE OR status = 'UNKNOWN'
          ORDER BY created_at DESC`,
      );
      return {
        tierDistribution: tierStats.rows,
        accounts: accounts.rows,
        reconciliationAlerts: unknownOrders.rows,
      };
    });
  }
}
