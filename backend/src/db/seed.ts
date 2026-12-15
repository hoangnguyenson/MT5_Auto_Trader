import pg from 'pg';
import { withPrivilegedContext } from './client.ts';
import { CANONICAL_CATEGORIES, CANONICAL_STRATEGIES, uuidv7 } from './schema/utils.ts';

export interface SeedSummary {
  rolesCount: number;
  permissionsCount: number;
  providersCount: number;
  plansCount: number;
  planPricesCount: number;
  entitlementFeaturesCount: number;
  entitlementsCount: number;
}

const SYSTEM_ROLES = [
  {
    code: 'USER',
    name: 'Customer Account',
    description: 'Standard SaaS customer restricted strictly to own tenant resources via RLS.',
  },
  {
    code: 'ADMIN',
    name: 'Operations Administrator',
    description: 'Customer support, billing, license, and MT5 operational administrator.',
  },
  {
    code: 'SUPER_ADMIN',
    name: 'Platform Super Administrator',
    description: 'Full administrative governance including RBAC assignment and safety policies.',
  },
] as const;

const SYSTEM_PERMISSIONS = [
  { code: 'profile:read', module: 'users', description: 'Read own profile and sessions' },
  { code: 'profile:write', module: 'users', description: 'Update own profile and security' },
  { code: 'subscriptions:read', module: 'billing', description: 'View own subscriptions' },
  { code: 'subscriptions:checkout', module: 'billing', description: 'Initiate plan checkout' },
  { code: 'subscriptions:cancel', module: 'billing', description: 'Cancel recurring renewal' },
  { code: 'payments:read', module: 'payments', description: 'View own invoices and payments' },
  { code: 'affiliate:redeem', module: 'affiliate', description: 'Redeem 15% time-extension credit' },
  { code: 'licenses:manage_own', module: 'licensing', description: 'Activate/deactivate own devices' },
  { code: 'mt5:manage_own', module: 'mt5', description: 'Register and monitor own MT5 accounts' },
  { code: 'trading:control_own', module: 'trading', description: 'Submit jobs and kill-switch on own MT5' },
  { code: 'admin:dashboard:read', module: 'admin', description: 'View SaaS KPIs and system health' },
  { code: 'admin:users:read', module: 'admin', description: 'Search and inspect customer accounts' },
  { code: 'admin:users:suspend', module: 'admin', description: 'Suspend or reactivate user accounts' },
  { code: 'admin:roles:assign', module: 'admin', description: 'Grant or revoke ADMIN/SUPER_ADMIN roles' },
  { code: 'admin:subscriptions:read', module: 'admin', description: 'Inspect customer subscriptions' },
  { code: 'admin:subscriptions:adjust', module: 'admin', description: 'Audited plan/expiry adjustment' },
  { code: 'admin:payments:read', module: 'admin', description: 'Inspect transactions and webhooks' },
  { code: 'admin:payments:refund', module: 'admin', description: 'Approve refund and affiliate clawback' },
  { code: 'admin:licenses:read', module: 'admin', description: 'Inspect licenses and devices' },
  { code: 'admin:licenses:revoke', module: 'admin', description: 'Revoke or reset customer licenses' },
  { code: 'admin:mt5:read', module: 'admin', description: 'Monitor agent connectivity and failed jobs' },
  { code: 'admin:trading:safety', module: 'admin', description: 'Configure global trading safety limits' },
  { code: 'admin:releases:publish', module: 'admin', description: 'Publish signed MT5 Agent releases' },
  { code: 'admin:audit:read', module: 'audit', description: 'Inspect tamper-evident audit ledger' },
] as const;

const PAYMENT_PROVIDERS = [
  {
    code: 'STRIPE',
    displayName: 'Stripe (International Cards & Recurring)',
    currencies: ['USD', 'VND'],
    fixed: true,
    recurring: true,
    offSession: true,
    refund: true,
    partialRefund: true,
  },
  {
    code: 'PAYPAL',
    displayName: 'PayPal (International Wallet & Subscriptions)',
    currencies: ['USD'],
    fixed: true,
    recurring: true,
    offSession: true,
    refund: true,
    partialRefund: true,
  },
  {
    code: 'MOMO',
    displayName: 'MoMo E-Wallet (Vietnam VND)',
    currencies: ['VND'],
    fixed: true,
    recurring: false,
    offSession: false,
    refund: true,
    partialRefund: true,
  },
  {
    code: 'VNPAY',
    displayName: 'VNPay QR & Domestic ATM/Cards (Vietnam VND)',
    currencies: ['VND'],
    fixed: true,
    recurring: false,
    offSession: false,
    refund: true,
    partialRefund: false,
  },
  {
    code: 'SEPAY_VIETQR',
    displayName: 'SePay VietQR Bank Transfer Webhook (Vietnam VND)',
    currencies: ['VND'],
    fixed: true,
    recurring: false,
    offSession: false,
    refund: false,
    partialRefund: false,
  },
  {
    code: 'SANDBOX_SIM',
    displayName: 'HMAC-Signed Sandbox Payment Simulator (Dev/Staging Only)',
    currencies: ['VND', 'USD'],
    fixed: true,
    recurring: true,
    offSession: true,
    refund: true,
    partialRefund: true,
  },
] as const;

const PLANS = [
  {
    code: 'FREE',
    name: '7-Day Free Trial (Demo Evaluation)',
    description: '7-day evaluation access on 1 MT5 Demo account with core EMA pullback strategy.',
    tierRank: 0,
    tierValueWeight: 100,
    isTrialEligible: true,
    trialDays: 7,
    gracePeriodDays: 0,
  },
  {
    code: 'BASIC',
    name: 'APEX SNIPER BASIC (Personal Real Trader)',
    description: 'Automated trading for 1 Real + 1 Demo MT5 account on FOREX & GOLD with News Shield.',
    tierRank: 1,
    tierValueWeight: 100,
    isTrialEligible: false,
    trialDays: 0,
    gracePeriodDays: 5,
  },
  {
    code: 'PRO',
    name: 'APEX SNIPER PRO VIP (AI 18D & Prop-Firm Shield)',
    description: 'Full AI 18D multi-strategy synthesis, Tournament 7, Prop-Firm Shield, all 7 strategies & 5 asset classes.',
    tierRank: 2,
    tierValueWeight: 200,
    isTrialEligible: false,
    trialDays: 0,
    gracePeriodDays: 5,
  },
] as const;

/**
 * Exact 17 canonical entitlement features from `docs/architecture/ENTITLEMENT_ARCHITECTURE.md:28-47`.
 */
const ENTITLEMENT_FEATURES = [
  { code: 'can_execute_new_trades', name: 'Execute New Automated Trades', valueType: 'BOOLEAN' },
  { code: 'allow_demo_mt5', name: 'Connect MT5 Demo Accounts', valueType: 'BOOLEAN' },
  { code: 'allow_real_mt5', name: 'Connect MT5 Real Accounts', valueType: 'BOOLEAN' },
  { code: 'max_demo_mt5_accounts', name: 'Maximum MT5 Demo Accounts', valueType: 'INTEGER' },
  { code: 'max_real_mt5_accounts', name: 'Maximum MT5 Real Accounts', valueType: 'INTEGER' },
  { code: 'max_activated_devices', name: 'Maximum Activated Windows Devices', valueType: 'INTEGER' },
  { code: 'max_execution_agents', name: 'Maximum Concurrent Execution Agents', valueType: 'INTEGER' },
  { code: 'max_lot_size', name: 'Maximum Order Lot Cap', valueType: 'DECIMAL' },
  { code: 'max_symbols', name: 'Maximum Simultaneous Trading Symbols', valueType: 'INTEGER' },
  { code: 'allowed_categories', name: 'Authorized Symbol Asset Classes', valueType: 'JSON_ARRAY' },
  { code: 'allowed_strategies', name: 'Authorized config.py Strategy Identifiers', valueType: 'JSON_ARRAY' },
  { code: 'allow_ai_18d', name: 'AI 18D LightGBM + Attention Engine', valueType: 'BOOLEAN' },
  { code: 'allow_tournament_7', name: 'Top-7 Strategy Tournament Engine', valueType: 'BOOLEAN' },
  { code: 'allow_prop_firm_shield', name: 'Automated Prop-Firm Rule Shield', valueType: 'BOOLEAN' },
  { code: 'allow_news_shield', name: 'High-Impact Economic News Filter Shield', valueType: 'BOOLEAN' },
  { code: 'max_backtest_days', name: 'Maximum Backtest Window (Days)', valueType: 'INTEGER' },
  { code: 'support_tier', name: 'Customer Support SLA Tier', valueType: 'STRING' },
] as const;

export async function seedDatabase(pool: pg.Pool): Promise<SeedSummary> {
  return withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
    const roleIds = new Map<string, string>();
    for (const r of SYSTEM_ROLES) {
      const res = await client.query<{ id: string }>(
        `INSERT INTO public.roles (id, code, name, description, is_system)
         VALUES ($1, $2, $3, $4, TRUE)
         ON CONFLICT (code) DO UPDATE
           SET name = EXCLUDED.name,
               description = EXCLUDED.description,
               is_system = TRUE
         RETURNING id`,
        [uuidv7(), r.code, r.name, r.description],
      );
      roleIds.set(r.code, res.rows[0]!.id);
    }

    const permIds = new Map<string, string>();
    for (const p of SYSTEM_PERMISSIONS) {
      const res = await client.query<{ id: string }>(
        `INSERT INTO public.permissions (id, code, module, description)
         VALUES ($1, $2, $3, $4)
         ON CONFLICT (code) DO UPDATE
           SET module = EXCLUDED.module,
               description = EXCLUDED.description
         RETURNING id`,
        [uuidv7(), p.code, p.module, p.description],
      );
      permIds.set(p.code, res.rows[0]!.id);
    }

    for (const p of SYSTEM_PERMISSIONS) {
      const pid = permIds.get(p.code)!;
      await client.query(
        `INSERT INTO public.role_permissions (role_id, permission_id)
         VALUES ($1, $2) ON CONFLICT DO NOTHING`,
        [roleIds.get('SUPER_ADMIN')!, pid],
      );
      if (!p.code.startsWith('admin:')) {
        await client.query(
          `INSERT INTO public.role_permissions (role_id, permission_id)
           VALUES ($1, $2) ON CONFLICT DO NOTHING`,
          [roleIds.get('USER')!, pid],
        );
      }
      if (p.code !== 'admin:roles:assign' && p.code !== 'admin:releases:publish') {
        await client.query(
          `INSERT INTO public.role_permissions (role_id, permission_id)
           VALUES ($1, $2) ON CONFLICT DO NOTHING`,
          [roleIds.get('ADMIN')!, pid],
        );
      }
    }

    for (const pp of PAYMENT_PROVIDERS) {
      const enabledByDefault = pp.code !== 'SANDBOX_SIM' || process.env.NODE_ENV !== 'production';
      await client.query(
        `INSERT INTO public.payment_providers (
           id, code, display_name, supported_currencies,
           supports_fixed_duration, supports_native_recurring,
           supports_off_session_charge, supports_programmatic_refund,
           supports_partial_refund, is_enabled
         )
         VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8, $9, $10)
         ON CONFLICT (code) DO UPDATE
           SET display_name = EXCLUDED.display_name,
               supported_currencies = EXCLUDED.supported_currencies,
               supports_fixed_duration = EXCLUDED.supports_fixed_duration,
               supports_native_recurring = EXCLUDED.supports_native_recurring,
               supports_off_session_charge = EXCLUDED.supports_off_session_charge,
               supports_programmatic_refund = EXCLUDED.supports_programmatic_refund,
               supports_partial_refund = EXCLUDED.supports_partial_refund`,
        [
          uuidv7(),
          pp.code,
          pp.displayName,
          JSON.stringify(pp.currencies),
          pp.fixed,
          pp.recurring,
          pp.offSession,
          pp.refund,
          pp.partialRefund,
          enabledByDefault,
        ],
      );
    }

    const planIds = new Map<string, string>();
    for (const pl of PLANS) {
      const res = await client.query<{ id: string }>(
        `INSERT INTO public.plans (
           id, code, name, description, tier_rank, tier_value_weight,
           is_trial_eligible, trial_days, grace_period_days, status
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'ACTIVE')
         ON CONFLICT (code) DO UPDATE
           SET name = EXCLUDED.name,
               description = EXCLUDED.description,
               tier_rank = EXCLUDED.tier_rank,
               tier_value_weight = EXCLUDED.tier_value_weight,
               is_trial_eligible = EXCLUDED.is_trial_eligible,
               trial_days = EXCLUDED.trial_days,
               grace_period_days = EXCLUDED.grace_period_days
         RETURNING id`,
        [
          uuidv7(),
          pl.code,
          pl.name,
          pl.description,
          pl.tierRank,
          pl.tierValueWeight,
          pl.isTrialEligible,
          pl.trialDays,
          pl.gracePeriodDays,
        ],
      );
      planIds.set(pl.code, res.rows[0]!.id);
    }

    const priceMatrix: Array<{
      planCode: 'FREE' | 'BASIC' | 'PRO';
      skuCode: string;
      currency: 'VND' | 'USD';
      billingModel: 'TRIAL' | 'RECURRING' | 'FIXED_DURATION';
      intervalMonths: number;
      durationDays: number;
      bonusDays: number;
      amountMinor: bigint;
    }> = [
      {
        planCode: 'FREE',
        skuCode: 'FREE_TRIAL_7D_USD',
        currency: 'USD',
        billingModel: 'TRIAL',
        intervalMonths: 0,
        durationDays: 7,
        bonusDays: 0,
        amountMinor: 0n,
      },
      {
        planCode: 'FREE',
        skuCode: 'FREE_TRIAL_7D_VND',
        currency: 'VND',
        billingModel: 'TRIAL',
        intervalMonths: 0,
        durationDays: 7,
        bonusDays: 0,
        amountMinor: 0n,
      },
    ];

    const intervals = [
      { months: 1, days: 30, bonus: 0, basicUsd: 5000n, basicVnd: 1250000n, proUsd: 10000n, proVnd: 2500000n },
      { months: 3, days: 90, bonus: 5, basicUsd: 13500n, basicVnd: 3375000n, proUsd: 27000n, proVnd: 6750000n },
      { months: 6, days: 180, bonus: 15, basicUsd: 25000n, basicVnd: 6250000n, proUsd: 50000n, proVnd: 12500000n },
      { months: 12, days: 365, bonus: 30, basicUsd: 45000n, basicVnd: 11250000n, proUsd: 90000n, proVnd: 22500000n },
    ] as const;

    for (const iv of intervals) {
      for (const bm of ['RECURRING', 'FIXED_DURATION'] as const) {
        const bmShort = bm === 'RECURRING' ? 'REC' : 'FIX';
        const bonus = bm === 'FIXED_DURATION' ? iv.bonus : 0;
        priceMatrix.push(
          {
            planCode: 'BASIC',
            skuCode: `BASIC_${bmShort}_${iv.months}M_USD`,
            currency: 'USD',
            billingModel: bm,
            intervalMonths: iv.months,
            durationDays: iv.days,
            bonusDays: bonus,
            amountMinor: iv.basicUsd,
          },
          {
            planCode: 'BASIC',
            skuCode: `BASIC_${bmShort}_${iv.months}M_VND`,
            currency: 'VND',
            billingModel: bm,
            intervalMonths: iv.months,
            durationDays: iv.days,
            bonusDays: bonus,
            amountMinor: iv.basicVnd,
          },
          {
            planCode: 'PRO',
            skuCode: `PRO_${bmShort}_${iv.months}M_USD`,
            currency: 'USD',
            billingModel: bm,
            intervalMonths: iv.months,
            durationDays: iv.days,
            bonusDays: bonus,
            amountMinor: iv.proUsd,
          },
          {
            planCode: 'PRO',
            skuCode: `PRO_${bmShort}_${iv.months}M_VND`,
            currency: 'VND',
            billingModel: bm,
            intervalMonths: iv.months,
            durationDays: iv.days,
            bonusDays: bonus,
            amountMinor: iv.proVnd,
          },
        );
      }
    }

    for (const pr of priceMatrix) {
      await client.query(
        `INSERT INTO public.plan_prices (
           id, plan_id, sku_code, currency, billing_model, interval_months,
           duration_days, bonus_days, amount_minor, is_active
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, TRUE)
         ON CONFLICT (sku_code) DO UPDATE
           SET amount_minor = EXCLUDED.amount_minor,
               duration_days = EXCLUDED.duration_days,
               bonus_days = EXCLUDED.bonus_days,
               is_active = TRUE`,
        [
          uuidv7(),
          planIds.get(pr.planCode)!,
          pr.skuCode,
          pr.currency,
          pr.billingModel,
          pr.intervalMonths,
          pr.durationDays,
          pr.bonusDays,
          pr.amountMinor.toString(),
        ],
      );
    }

    const featureIds = new Map<string, string>();
    for (const ef of ENTITLEMENT_FEATURES) {
      const res = await client.query<{ id: string }>(
        `INSERT INTO public.entitlement_features (id, code, name, description, value_type)
         VALUES ($1, $2, $3, $4, $5)
         ON CONFLICT (code) DO UPDATE
           SET name = EXCLUDED.name,
               description = EXCLUDED.description,
               value_type = EXCLUDED.value_type
         RETURNING id`,
        [uuidv7(), ef.code, ef.name, ef.name, ef.valueType],
      );
      featureIds.set(ef.code, res.rows[0]!.id);
    }

    // Aligned 1:1 with ENTITLEMENT_ARCHITECTURE.md:28-47 & config.py:20-28
    const planEntitlementMatrix: Record<
      'FREE' | 'BASIC' | 'PRO',
      Array<{
        code: (typeof ENTITLEMENT_FEATURES)[number]['code'];
        boolVal?: boolean;
        intVal?: number;
        decVal?: string | null;
        jsonVal?: unknown;
        strVal?: string;
      }>
    > = {
      FREE: [
        { code: 'can_execute_new_trades', boolVal: true },
        { code: 'allow_demo_mt5', boolVal: true },
        { code: 'allow_real_mt5', boolVal: false },
        { code: 'max_demo_mt5_accounts', intVal: 1 },
        { code: 'max_real_mt5_accounts', intVal: 0 },
        { code: 'max_activated_devices', intVal: 1 },
        { code: 'max_execution_agents', intVal: 1 },
        { code: 'max_lot_size', decVal: '0.01' },
        { code: 'max_symbols', intVal: 2 },
        { code: 'allowed_categories', jsonVal: ['FOREX', 'GOLD'] },
        { code: 'allowed_strategies', jsonVal: ['TREND_PULLBACK_EMA'] },
        { code: 'allow_ai_18d', boolVal: false },
        { code: 'allow_tournament_7', boolVal: false },
        { code: 'allow_prop_firm_shield', boolVal: false },
        { code: 'allow_news_shield', boolVal: false },
        { code: 'max_backtest_days', intVal: 30 },
        { code: 'support_tier', strVal: 'COMMUNITY' },
      ],
      BASIC: [
        { code: 'can_execute_new_trades', boolVal: true },
        { code: 'allow_demo_mt5', boolVal: true },
        { code: 'allow_real_mt5', boolVal: true },
        { code: 'max_demo_mt5_accounts', intVal: 1 },
        { code: 'max_real_mt5_accounts', intVal: 1 },
        { code: 'max_activated_devices', intVal: 1 },
        { code: 'max_execution_agents', intVal: 1 },
        { code: 'max_lot_size', decVal: '0.50' },
        { code: 'max_symbols', intVal: 5 },
        { code: 'allowed_categories', jsonVal: ['FOREX', 'GOLD'] },
        {
          code: 'allowed_strategies',
          jsonVal: [
            'TREND_PULLBACK_EMA',
            'SCALP_EMA_RIBBON_M5',
            'VOLATILITY_BREAKOUT',
            'BB_RSI_SNIPER_SCALP',
          ],
        },
        { code: 'allow_ai_18d', boolVal: false },
        { code: 'allow_tournament_7', boolVal: false },
        { code: 'allow_prop_firm_shield', boolVal: false },
        { code: 'allow_news_shield', boolVal: true },
        { code: 'max_backtest_days', intVal: 365 },
        { code: 'support_tier', strVal: 'STANDARD' },
      ],
      PRO: [
        { code: 'can_execute_new_trades', boolVal: true },
        { code: 'allow_demo_mt5', boolVal: true },
        { code: 'allow_real_mt5', boolVal: true },
        { code: 'max_demo_mt5_accounts', intVal: 3 },
        { code: 'max_real_mt5_accounts', intVal: 3 },
        { code: 'max_activated_devices', intVal: 2 },
        { code: 'max_execution_agents', intVal: 2 },
        { code: 'max_lot_size', decVal: null },
        { code: 'max_symbols', intVal: 13 },
        { code: 'allowed_categories', jsonVal: [...CANONICAL_CATEGORIES] },
        { code: 'allowed_strategies', jsonVal: [...CANONICAL_STRATEGIES] },
        { code: 'allow_ai_18d', boolVal: true },
        { code: 'allow_tournament_7', boolVal: true },
        { code: 'allow_prop_firm_shield', boolVal: true },
        { code: 'allow_news_shield', boolVal: true },
        { code: 'max_backtest_days', intVal: 3650 },
        { code: 'support_tier', strVal: 'VIP_24_7' },
      ],
    };

    let entitlementsCount = 0;
    for (const planCode of ['FREE', 'BASIC', 'PRO'] as const) {
      const pid = planIds.get(planCode)!;
      for (const item of planEntitlementMatrix[planCode]) {
        entitlementsCount += 1;
        await client.query(
          `INSERT INTO public.entitlements (
             id, plan_id, feature_id, bool_value, int_value, decimal_value, json_value, string_value
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
           ON CONFLICT (plan_id, feature_id) DO UPDATE
             SET bool_value = EXCLUDED.bool_value,
                 int_value = EXCLUDED.int_value,
                 decimal_value = EXCLUDED.decimal_value,
                 json_value = EXCLUDED.json_value,
                 string_value = EXCLUDED.string_value`,
          [
            uuidv7(),
            pid,
            featureIds.get(item.code)!,
            item.boolVal ?? null,
            item.intVal ?? null,
            item.decVal ?? null,
            item.jsonVal !== undefined ? JSON.stringify(item.jsonVal) : null,
            item.strVal ?? null,
          ],
        );
      }
    }

    return {
      rolesCount: SYSTEM_ROLES.length,
      permissionsCount: SYSTEM_PERMISSIONS.length,
      providersCount: PAYMENT_PROVIDERS.length,
      plansCount: PLANS.length,
      planPricesCount: priceMatrix.length,
      entitlementFeaturesCount: ENTITLEMENT_FEATURES.length,
      entitlementsCount,
    };
  });
}
