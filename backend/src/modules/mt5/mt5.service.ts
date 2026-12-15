import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withTenantContext } from '../../db/client.ts';
import { CANONICAL_STRATEGIES, uuidv7 } from '../../db/schema/utils.ts';
import { getGlobalTradingSafetyPolicy } from '../admin/safety_policy.ts';
import { enforceWallClockSubscriptionExpiryInsideTx } from '../entitlements/entitlement.service.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';

const FORBIDDEN_CREDENTIAL_KEY_REGEX =
  /(password|passwd|pwd|investor_pass|master_pass|private_key|secret_key|totp_secret)/i;

export type AssetCategory = 'FOREX' | 'GOLD' | 'INDEX' | 'ENERGY' | 'CRYPTO';

const KNOWN_FOREX_CURRENCIES = new Set([
  'EUR',
  'USD',
  'GBP',
  'JPY',
  'AUD',
  'NZD',
  'CAD',
  'CHF',
]);

/**
 * Mirrors `config.py:normalize_canonical_symbol` and `INSTRUMENT_CATALOG` (`FOREX`, `GOLD`, `INDEX`, `ENERGY`, `CRYPTO`).
 */
export function classifyTradingSymbol(rawSymbol: string): {
  canonicalSymbol: string;
  category: AssetCategory;
} {
  const s = rawSymbol.trim().toUpperCase();
  if (!s) {
    throw new AppError(400, 'INVALID_TRADING_SYMBOL', 'Trading symbol cannot be empty.');
  }

  if (s.includes('XAU') || s.includes('XAG') || s.startsWith('GOLD') || s.startsWith('SILVER')) {
    return { canonicalSymbol: s.includes('XAG') ? 'XAGUSD' : 'XAUUSD', category: 'GOLD' };
  }
  if (
    s.includes('USTEC') ||
    s.includes('NAS100') ||
    s.includes('US100') ||
    s.includes('NDX')
  ) {
    return { canonicalSymbol: 'NAS100', category: 'INDEX' };
  }
  if (s.includes('US500') || s.includes('SPX') || s.includes('SP500')) {
    return { canonicalSymbol: 'US500', category: 'INDEX' };
  }
  if (s.includes('US30') || s.includes('DJ30') || s.includes('WS30')) {
    return { canonicalSymbol: 'US30', category: 'INDEX' };
  }
  if (
    s.includes('GER40') ||
    s.includes('DE40') ||
    s.includes('DAX') ||
    s.includes('UK100') ||
    s.includes('JP225')
  ) {
    return { canonicalSymbol: s.replace(/[MC.]$/i, ''), category: 'INDEX' };
  }
  if (
    s.includes('OIL') ||
    s.includes('XTI') ||
    s.includes('WTI') ||
    s.includes('XBR') ||
    s.includes('BRENT') ||
    s.includes('NGAS')
  ) {
    return { canonicalSymbol: 'USOIL', category: 'ENERGY' };
  }
  if (
    s.includes('BTC') ||
    s.includes('ETH') ||
    s.includes('SOL') ||
    s.includes('XRP') ||
    s.includes('BNB')
  ) {
    return { canonicalSymbol: s.includes('BTC') ? 'BTCUSD' : s.replace(/[MC.]$/i, ''), category: 'CRYPTO' };
  }

  // Strip common broker suffixes (`EURUSDm`, `EURUSDc`, `EURUSD.a`, `EURUSD.pro`)
  const baseFx = s.replace(/(\.PRO|\.CASH|\.A|[MC])$/i, '');
  if (
    baseFx.length === 6 &&
    KNOWN_FOREX_CURRENCIES.has(baseFx.slice(0, 3)) &&
    KNOWN_FOREX_CURRENCIES.has(baseFx.slice(3, 6))
  ) {
    return { canonicalSymbol: baseFx, category: 'FOREX' };
  }

  throw new AppError(
    400,
    'UNSUPPORTED_TRADING_SYMBOL',
    `Unsupported or unrecognized trading instrument "${rawSymbol}".`,
  );
}

export function buildDefaultAllowedSymbols(
  allowedCategories: string[],
  maxSymbols: number,
): string[] {
  const candidates: Array<{ sym: string; cat: AssetCategory }> = [
    { sym: 'EURUSD', cat: 'FOREX' },
    { sym: 'XAUUSD', cat: 'GOLD' },
    { sym: 'GBPUSD', cat: 'FOREX' },
  ];
  const cap = Math.max(1, maxSymbols || 2);
  const filtered = candidates
    .filter((c) => allowedCategories.length === 0 || allowedCategories.includes(c.cat))
    .map((c) => c.sym);
  return (filtered.length > 0 ? filtered : ['EURUSD']).slice(0, cap);
}

export function assertZeroCredentialFields(payload: unknown): void {
  if (!payload || typeof payload !== 'object') {
    return;
  }
  if (Array.isArray(payload)) {
    for (const elem of payload) {
      assertZeroCredentialFields(elem);
    }
    return;
  }
  for (const [key, val] of Object.entries(payload as Record<string, unknown>)) {
    if (FORBIDDEN_CREDENTIAL_KEY_REGEX.test(key)) {
      throw new AppError(
        400,
        'MT5_PASSWORD_UPLOAD_FORBIDDEN',
        `Field "${key}" is strictly prohibited. Never transmit MT5 trading passwords to the cloud; enter credentials only inside your local MetaTrader 5 terminal.`,
      );
    }
    assertZeroCredentialFields(val);
  }
}

export interface RegisterMt5AccountInput {
  mt5Login: string;
  brokerName: string;
  brokerServer: string;
  accountMode: 'DEMO' | 'REAL';
  accountCurrency?: string;
  isPropFirm?: boolean;
  propFirmProfile?: string;
}

export interface UpdateTradingConfigInput {
  strategyMethod?: string;
  entryTimeframe?: 'M1' | 'M5' | 'M15' | 'M30' | 'H1' | 'H4';
  symbols?: string[];
  riskPerTradePct?: number;
  maxLotCap?: number;
  maxOpenTrades?: number;
  maxDailyDdPct?: number;
  maxTotalDdPct?: number;
  killSwitchScope?: 'BOT_POSITIONS_ONLY' | 'ALL_ACCOUNT_POSITIONS';
  parametersJson?: Record<string, unknown>;
}

export class Mt5AccountService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  public async registerMt5Account(
    userId: string,
    input: RegisterMt5AccountInput,
    meta: RequestMeta,
  ) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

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
        [userId],
      );
      const ent = entRes.rows[0];
      if (!ent || !ent.can_execute_new_trades) {
        throw new AppError(
          403,
          'ACTIVE_SUBSCRIPTION_REQUIRED',
          'An active trial or paid subscription is required to register MT5 accounts.',
        );
      }

      if (input.accountMode === 'REAL' && !ent.allow_real_mt5) {
        throw new AppError(
          403,
          'REAL_MT5_NOT_ENTITLED',
          'Your current plan supports MT5 Demo accounts only. Upgrade to BASIC or PRO for Real MT5 accounts.',
        );
      }
      if (input.accountMode === 'DEMO' && !ent.allow_demo_mt5) {
        throw new AppError(403, 'DEMO_MT5_NOT_ENTITLED', 'Demo MT5 is not enabled on your plan.');
      }
      if (input.isPropFirm && !ent.allow_prop_firm_shield) {
        throw new AppError(
          403,
          'PROP_FIRM_SHIELD_NOT_ENTITLED',
          'Prop-Firm Institutional Shield requires the PRO VIP subscription plan.',
        );
      }

      const licRes = await client.query<{ id: string }>(
        `SELECT id FROM public.licenses WHERE user_id = $1 AND is_primary = TRUE LIMIT 1`,
        [userId],
      );
      const licenseId = licRes.rows[0]?.id ?? null;

      // Return existing PENDING_AGENT_PROOF or ACTIVE record if user registers the same (mt5Login, brokerServer)
      const existing = await client.query<{ id: string; status: string }>(
        `SELECT id, status
           FROM public.mt5_accounts
          WHERE user_id = $1 AND mt5_login = $2 AND broker_server = $3 AND status <> 'UNBOUND'
          LIMIT 1`,
        [userId, input.mt5Login, input.brokerServer],
      );
      if (existing.rows[0]) {
        throw new AppError(
          409,
          'MT5_ACCOUNT_ALREADY_REGISTERED',
          'This MT5 login and server is already registered on your account.',
          { accountId: existing.rows[0].id, status: existing.rows[0].status },
        );
      }

      const accountId = uuidv7();
      const defaultStrategy = ent.allowed_strategies.includes('AI_SUPER_SYNTHESIS')
        ? 'AI_SUPER_SYNTHESIS'
        : (ent.allowed_strategies[0] ?? 'TREND_PULLBACK_EMA');
      const planMaxLot = ent.max_lot_size ? Number(ent.max_lot_size) : 1.0;
      const defaultMaxLot = Math.min(1.0, planMaxLot > 0 ? planMaxLot : 1.0).toFixed(2);

      // MED-02 Anti-Squatting: always register in PENDING_AGENT_PROOF until live local Windows Agent proves IPC attachment!
      await client.query(
        `INSERT INTO public.mt5_accounts (
           id, user_id, license_id, mt5_login, broker_name, broker_server,
           account_mode, account_currency, is_prop_firm, prop_firm_profile,
           status, connection_state
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'PENDING_AGENT_PROOF', 'OFFLINE')`,
        [
          accountId,
          userId,
          licenseId,
          input.mt5Login,
          input.brokerName,
          input.brokerServer,
          input.accountMode,
          (input.accountCurrency ?? 'USD').toUpperCase(),
          Boolean(input.isPropFirm),
          input.propFirmProfile ?? 'AUTO_DETECT',
        ],
      );

      const configId = uuidv7();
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
         )`,
        [configId, userId, accountId, defaultStrategy, JSON.stringify(defaultSymbols), defaultMaxLot],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'MT5_ACCOUNT_REGISTERED_PENDING_PROOF',
        targetType: 'mt5_account',
        targetId: accountId,
        afterState: {
          mt5Login: input.mt5Login,
          brokerName: input.brokerName,
          brokerServer: input.brokerServer,
          accountMode: input.accountMode,
          status: 'PENDING_AGENT_PROOF',
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        id: accountId,
        mt5Login: input.mt5Login,
        brokerName: input.brokerName,
        brokerServer: input.brokerServer,
        accountMode: input.accountMode,
        status: 'PENDING_AGENT_PROOF',
        connectionState: 'OFFLINE',
        configVersion: 1,
        defaultStrategy,
      };
    });
  }

  public async listMyMt5Accounts(userId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query(
        `SELECT m.id, m.agent_id, m.device_id, m.license_id, m.mt5_login,
                m.broker_name, m.broker_server, m.account_mode, m.account_currency,
                m.is_prop_firm, m.prop_firm_profile, m.status, m.ownership_verified_at,
                m.connection_state, m.latest_balance, m.latest_equity, m.floating_pnl,
                m.daily_dd_pct, m.overall_dd_pct, m.open_bot_positions, m.last_synced_at,
                m.created_at,
                tc.config_version, tc.auto_trade_enabled, tc.strategy_method,
                tc.entry_timeframe, tc.symbols, tc.risk_per_trade_pct, tc.max_lot_cap,
                tc.max_open_trades, tc.max_daily_dd_pct, tc.max_total_dd_pct,
                tc.kill_switch_scope, tc.kill_switch_latched
           FROM public.mt5_accounts m
           LEFT JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id
          WHERE m.user_id = $1 AND m.status <> 'UNBOUND'
          ORDER BY m.created_at DESC`,
        [userId],
      );
      return { accounts: res.rows };
    });
  }

  public async getMt5AccountDetail(userId: string, accountId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query(
        `SELECT m.id, m.agent_id, m.device_id, m.license_id, m.mt5_login,
                m.broker_name, m.broker_server, m.account_mode, m.account_currency,
                m.is_prop_firm, m.prop_firm_profile, m.status, m.ownership_verified_at,
                m.connection_state, m.latest_balance, m.latest_equity, m.floating_pnl,
                m.daily_dd_pct, m.overall_dd_pct, m.open_bot_positions, m.last_synced_at,
                m.created_at,
                tc.config_version, tc.auto_trade_enabled, tc.strategy_method,
                tc.entry_timeframe, tc.symbols, tc.risk_per_trade_pct, tc.max_lot_cap,
                tc.max_open_trades, tc.max_daily_dd_pct, tc.max_total_dd_pct,
                tc.kill_switch_scope, tc.kill_switch_latched, tc.parameters_json,
                a.status AS agent_status, a.agent_version, a.mt5_terminal_running,
                a.broker_connected, a.algo_trading_enabled, a.last_heartbeat_at
           FROM public.mt5_accounts m
           LEFT JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id
           LEFT JOIN public.agents a ON a.id = m.agent_id
          WHERE m.id = $1 AND m.user_id = $2`,
        [accountId, userId],
      );
      const row = res.rows[0];
      if (!row || row.status === 'UNBOUND') {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'MT5 account not found.');
      }

      const lastHeartbeatMs = row.last_heartbeat_at
        ? new Date(row.last_heartbeat_at as string).getTime()
        : 0;
      const isAgentLive = lastHeartbeatMs > 0 && Date.now() - lastHeartbeatMs <= 90_000;

      return { account: row, isAgentLive };
    });
  }

  public async updateTradingConfiguration(
    userId: string,
    accountId: string,
    input: UpdateTradingConfigInput,
    meta: RequestMeta,
  ) {
    assertZeroCredentialFields(input);
    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    if (input.maxLotCap !== undefined && input.maxLotCap > globalSafety.maxLotCapCeiling) {
      throw new AppError(
        403,
        'GLOBAL_SAFETY_LOT_CEILING_EXCEEDED',
        `Requested maxLotCap (${input.maxLotCap}) exceeds platform global safety ceiling (${globalSafety.maxLotCapCeiling}).`,
      );
    }
    if (
      input.maxOpenTrades !== undefined &&
      input.maxOpenTrades > globalSafety.maxOpenPositionsCeiling
    ) {
      throw new AppError(
        403,
        'GLOBAL_SAFETY_OPEN_POSITIONS_EXCEEDED',
        `Requested maxOpenTrades (${input.maxOpenTrades}) exceeds platform global safety ceiling (${globalSafety.maxOpenPositionsCeiling}).`,
      );
    }
    if (
      input.riskPerTradePct !== undefined &&
      input.riskPerTradePct > globalSafety.maxRiskPerTradePctCeiling
    ) {
      throw new AppError(
        403,
        'GLOBAL_SAFETY_RISK_PCT_EXCEEDED',
        `Requested riskPerTradePct (${input.riskPerTradePct}%) exceeds platform global safety ceiling (${globalSafety.maxRiskPerTradePctCeiling}%).`,
      );
    }
    if (
      input.maxDailyDdPct !== undefined &&
      input.maxDailyDdPct > globalSafety.maxDailyLossPctCeiling
    ) {
      throw new AppError(
        403,
        'GLOBAL_SAFETY_DAILY_DD_EXCEEDED',
        `Requested maxDailyDdPct (${input.maxDailyDdPct}%) exceeds platform global safety ceiling (${globalSafety.maxDailyLossPctCeiling}%).`,
      );
    }
    if (
      input.maxTotalDdPct !== undefined &&
      input.maxTotalDdPct > globalSafety.maxTotalDdPctCeiling
    ) {
      throw new AppError(
        403,
        'GLOBAL_SAFETY_TOTAL_DD_EXCEEDED',
        `Requested maxTotalDdPct (${input.maxTotalDdPct}%) exceeds platform global safety ceiling (${globalSafety.maxTotalDdPctCeiling}%).`,
      );
    }

    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

      const accRes = await client.query<{
        id: string;
        status: string;
        agent_id: string | null;
        device_id: string | null;
      }>(
        `SELECT id, status, agent_id, device_id
           FROM public.mt5_accounts
          WHERE id = $1 AND user_id = $2
          FOR UPDATE`,
        [accountId, userId],
      );
      const acc = accRes.rows[0];
      if (!acc || acc.status === 'UNBOUND') {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'MT5 account not found.');
      }

      const entRes = await client.query<{
        can_execute_new_trades: boolean;
        max_lot_size: string | null;
        allowed_strategies: string[];
        allowed_categories: string[];
        compiled_features: Record<string, unknown>;
      }>(
        `SELECT can_execute_new_trades, max_lot_size, allowed_strategies,
                allowed_categories, compiled_features
           FROM public.subscription_entitlement_snapshots
          WHERE user_id = $1 AND is_current = TRUE
          LIMIT 1`,
        [userId],
      );
      const ent = entRes.rows[0];

      if (input.strategyMethod !== undefined) {
        if (
          !(CANONICAL_STRATEGIES as readonly string[]).includes(input.strategyMethod)
        ) {
          throw new AppError(400, 'INVALID_STRATEGY_CODE', 'Unknown trading strategy code.');
        }
        if (!ent || !ent.allowed_strategies.includes(input.strategyMethod)) {
          throw new AppError(
            403,
            'STRATEGY_NOT_ENTITLED',
            `Strategy ${input.strategyMethod} is not included in your current subscription plan.`,
          );
        }
      }

      if (input.maxLotCap !== undefined && ent?.max_lot_size !== null && ent?.max_lot_size !== undefined) {
        const planLotCeiling = Number(ent.max_lot_size);
        if (planLotCeiling > 0 && input.maxLotCap > planLotCeiling) {
          throw new AppError(
            403,
            'LOT_EXCEEDS_PLAN_LIMIT',
            `Requested maxLotCap (${input.maxLotCap}) exceeds your plan limit (${planLotCeiling}).`,
          );
        }
      }

      let normalizedSymbols: string[] | null = null;
      if (input.symbols !== undefined) {
        if (!ent) {
          throw new AppError(
            403,
            'ACTIVE_SUBSCRIPTION_REQUIRED',
            'Active subscription required to configure trading symbols.',
          );
        }
        const planMaxSymbols = Number(ent.compiled_features?.max_symbols ?? 0);
        const deduped: string[] = [];
        for (const rawSym of input.symbols) {
          const { canonicalSymbol, category } = classifyTradingSymbol(rawSym);
          if (!ent.allowed_categories.includes(category)) {
            throw new AppError(
              403,
              'ASSET_CATEGORY_NOT_ENTITLED',
              `Instrument ${rawSym} belongs to category ${category}, which is not included in your current plan (${ent.allowed_categories.join(', ')}).`,
            );
          }
          if (!deduped.includes(canonicalSymbol)) {
            deduped.push(canonicalSymbol);
          }
        }
        if (planMaxSymbols > 0 && deduped.length > planMaxSymbols) {
          throw new AppError(
            403,
            'SYMBOL_COUNT_EXCEEDS_PLAN_LIMIT',
            `Requested ${deduped.length} symbols exceeds your plan limit of ${planMaxSymbols} symbols.`,
          );
        }
        normalizedSymbols = deduped;
      }

      const existingCfgRes = await client.query<{
        risk_per_trade_pct: string;
        max_lot_cap: string;
        max_open_trades: number;
        max_daily_dd_pct: string;
        max_total_dd_pct: string;
      }>(
        `SELECT risk_per_trade_pct, max_lot_cap, max_open_trades,
                max_daily_dd_pct, max_total_dd_pct
           FROM public.trading_configurations
          WHERE mt5_account_id = $1 AND user_id = $2
          FOR UPDATE`,
        [accountId, userId],
      );
      const existingCfg = existingCfgRes.rows[0];
      if (!existingCfg) {
        throw new AppError(404, 'MT5_CONFIG_NOT_FOUND', 'MT5 trading configuration not found.');
      }

      const effectiveRiskPct =
        input.riskPerTradePct !== undefined
          ? input.riskPerTradePct
          : Math.min(Number(existingCfg.risk_per_trade_pct), globalSafety.maxRiskPerTradePctCeiling);
      const effectiveLotCap =
        input.maxLotCap !== undefined
          ? input.maxLotCap
          : Math.min(Number(existingCfg.max_lot_cap), globalSafety.maxLotCapCeiling);
      const effectiveOpenTrades =
        input.maxOpenTrades !== undefined
          ? input.maxOpenTrades
          : Math.min(Number(existingCfg.max_open_trades), globalSafety.maxOpenPositionsCeiling);
      const effectiveDailyDd =
        input.maxDailyDdPct !== undefined
          ? input.maxDailyDdPct
          : Math.min(Number(existingCfg.max_daily_dd_pct), globalSafety.maxDailyLossPctCeiling);
      const effectiveTotalDd =
        input.maxTotalDdPct !== undefined
          ? input.maxTotalDdPct
          : Math.min(Number(existingCfg.max_total_dd_pct), globalSafety.maxTotalDdPctCeiling);

      if (effectiveDailyDd > effectiveTotalDd) {
        throw new AppError(
          400,
          'INVALID_DRAWDOWN_ORDER',
          `maxDailyDdPct (${effectiveDailyDd}%) cannot exceed maxTotalDdPct (${effectiveTotalDd}%).`,
        );
      }

      const updRes = await client.query<{
        config_version: number;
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
        `UPDATE public.trading_configurations
            SET config_version = config_version + 1,
                strategy_method = COALESCE($3, strategy_method),
                entry_timeframe = COALESCE($4, entry_timeframe),
                symbols = COALESCE($5::jsonb, symbols),
                risk_per_trade_pct = $6,
                max_lot_cap = $7,
                max_open_trades = $8,
                max_daily_dd_pct = $9,
                max_total_dd_pct = $10,
                kill_switch_scope = COALESCE($11, kill_switch_scope),
                parameters_json = COALESCE($12::jsonb, parameters_json)
          WHERE mt5_account_id = $1 AND user_id = $2
          RETURNING config_version, strategy_method, entry_timeframe, symbols,
                    risk_per_trade_pct, max_lot_cap, max_open_trades,
                    max_daily_dd_pct, max_total_dd_pct, kill_switch_scope, kill_switch_latched`,
        [
          accountId,
          userId,
          input.strategyMethod ?? null,
          input.entryTimeframe ?? null,
          normalizedSymbols ? JSON.stringify(normalizedSymbols) : null,
          effectiveRiskPct.toFixed(2),
          effectiveLotCap.toFixed(2),
          effectiveOpenTrades,
          effectiveDailyDd.toFixed(2),
          effectiveTotalDd.toFixed(2),
          input.killSwitchScope ?? null,
          input.parametersJson ? JSON.stringify(input.parametersJson) : null,
        ],
      );
      const updated = updRes.rows[0]!;

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'MT5_TRADING_CONFIG_UPDATED',
        targetType: 'mt5_account',
        targetId: accountId,
        afterState: updated as unknown as Record<string, unknown>,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { mt5AccountId: accountId, configuration: updated };
    });
  }

  public async requestConnectMt5Account(userId: string, accountId: string, meta: RequestMeta) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{
        id: string;
        status: string;
        agent_id: string | null;
        device_id: string | null;
      }>(
        `SELECT id, status, agent_id, device_id
           FROM public.mt5_accounts
          WHERE id = $1 AND user_id = $2
          FOR UPDATE`,
        [accountId, userId],
      );
      const acc = res.rows[0];
      if (!acc || acc.status === 'UNBOUND') {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'MT5 account not found.');
      }

      await client.query(
        `UPDATE public.mt5_accounts
            SET connection_state = CASE WHEN status = 'ACTIVE' THEN 'CONNECTING' ELSE 'AWAITING_LOCAL_AGENT' END
          WHERE id = $1`,
        [accountId],
      );

      let reconcileJobId: string | null = null;
      if (acc.status === 'ACTIVE' && acc.agent_id && acc.device_id) {
        reconcileJobId = uuidv7();
        const expiresAt = new Date(Date.now() + 5 * 60_000);
        await client.query(
          `INSERT INTO public.execution_jobs (
             id, user_id, agent_id, device_id, mt5_account_id,
             idempotency_key, job_type, status, queued_at, expires_at
           )
           VALUES ($1, $2, $3, $4, $5, $6, 'RECONCILE_ACCOUNT', 'QUEUED', NOW(), $7)`,
          [
            reconcileJobId,
            userId,
            acc.agent_id,
            acc.device_id,
            accountId,
            `connect-reconcile:${reconcileJobId}`,
            expiresAt,
          ],
        );
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, NULL, 'QUEUED', 'USER', 'Manual MT5 connect sync')`,
          [uuidv7(), reconcileJobId, userId],
        );
      }

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'MT5_ACCOUNT_CONNECT_REQUESTED',
        targetType: 'mt5_account',
        targetId: accountId,
        afterState: { status: acc.status, reconcileJobId },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        mt5AccountId: accountId,
        status: acc.status,
        reconcileJobId,
      };
    });
  }

  public async disconnectMt5Account(userId: string, accountId: string, meta: RequestMeta) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{
        id: string;
        status: string;
        agent_id: string | null;
        device_id: string | null;
      }>(
        `SELECT id, status, agent_id, device_id
           FROM public.mt5_accounts
          WHERE id = $1 AND user_id = $2
          FOR UPDATE`,
        [accountId, userId],
      );
      const acc = res.rows[0];
      if (!acc || acc.status === 'UNBOUND') {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'MT5 account not found.');
      }

      await client.query(
        `UPDATE public.mt5_accounts SET connection_state = 'DISCONNECTED_BY_USER' WHERE id = $1`,
        [accountId],
      );
      await client.query(
        `UPDATE public.trading_configurations SET auto_trade_enabled = FALSE WHERE mt5_account_id = $1`,
        [accountId],
      );

      let stopJobId: string | null = null;
      if (acc.status === 'ACTIVE' && acc.agent_id && acc.device_id) {
        stopJobId = uuidv7();
        await client.query(
          `INSERT INTO public.execution_jobs (
             id, user_id, agent_id, device_id, mt5_account_id,
             idempotency_key, job_type, status, queued_at, expires_at
           )
           VALUES ($1, $2, $3, $4, $5, $6, 'STOP_AUTO_TRADE', 'QUEUED', NOW(), NOW() + INTERVAL '10 minutes')`,
          [
            stopJobId,
            userId,
            acc.agent_id,
            acc.device_id,
            accountId,
            `disconnect-stop:${stopJobId}`,
          ],
        );
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, NULL, 'QUEUED', 'USER', 'Manual MT5 account disconnect')`,
          [uuidv7(), stopJobId, userId],
        );
      }

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'MT5_ACCOUNT_DISCONNECTED',
        targetType: 'mt5_account',
        targetId: accountId,
        afterState: { connectionState: 'DISCONNECTED_BY_USER', stopJobId },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        mt5AccountId: accountId,
        connectionState: 'DISCONNECTED_BY_USER',
        autoTradeEnabled: false,
        stopJobId,
      };
    });
  }

  public async unbindMt5Account(userId: string, accountId: string, meta: RequestMeta) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{ id: string; status: string }>(
        `SELECT id, status FROM public.mt5_accounts WHERE id = $1 AND user_id = $2 FOR UPDATE`,
        [accountId, userId],
      );
      const acc = res.rows[0];
      if (!acc || acc.status === 'UNBOUND') {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'MT5 account not found.');
      }

      await client.query(
        `UPDATE public.mt5_accounts
            SET status = 'UNBOUND',
                connection_state = 'OFFLINE',
                unbound_at = NOW()
          WHERE id = $1`,
        [accountId],
      );
      await client.query(
        `UPDATE public.trading_configurations SET auto_trade_enabled = FALSE WHERE mt5_account_id = $1`,
        [accountId],
      );

      const cancelledJobs = await client.query<{ id: string; old_status: string }>(
        `WITH target AS (
           SELECT id, status AS old_status
             FROM public.execution_jobs
            WHERE mt5_account_id = $1 AND user_id = $2
              AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
            FOR UPDATE
         )
         UPDATE public.execution_jobs j
            SET status = 'CANCELLED',
                safe_error_message = 'MT5 account unbound by customer'
           FROM target
          WHERE j.id = target.id
          RETURNING j.id, target.old_status`,
        [accountId, userId],
      );
      for (const cj of cancelledJobs.rows) {
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, $4, 'CANCELLED', 'USER', 'MT5 account unbound')`,
          [uuidv7(), cj.id, userId, cj.old_status],
        );
      }

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'MT5_ACCOUNT_UNBOUND',
        targetType: 'mt5_account',
        targetId: accountId,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { unboundAccountId: accountId, status: 'UNBOUND' };
    });
  }
}
