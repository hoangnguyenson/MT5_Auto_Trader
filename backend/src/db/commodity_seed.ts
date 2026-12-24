import crypto from 'node:crypto';
import pg from 'pg';
import { withPrivilegedContext } from './client.ts';
import { uuidv7 } from './schema/utils.ts';

export interface CommoditySeedSummary {
  brokersCount: number;
  instrumentsCount: number;
  capitalTiersCount: number;
  strategiesCount: number;
  aiModelsCount: number;
  commodityEntitlementFeaturesCount: number;
}

const COMMODITY_PERMISSIONS = [
  {
    code: 'commodity:read_own',
    module: 'commodity',
    description: 'Read own MXV commodity accounts, orders, positions, and backtests',
  },
  {
    code: 'commodity:manage_own',
    module: 'commodity',
    description: 'Bind commodity accounts, configure risk limits, and trigger kill-switch',
  },
  {
    code: 'commodity:advisory:confirm',
    module: 'commodity',
    description: 'Confirm advisor-configured Tier-3 (>500M VND) bespoke portfolio mandate',
  },
  {
    code: 'admin:commodity:manage',
    module: 'admin',
    description: 'Publish versioned MXV instrument specs, FND cutoffs, and margin schedules',
  },
  {
    code: 'admin:commodity:advisory_approve',
    module: 'admin',
    description: 'Author and sign Tier-3 (>500M VND) Bespoke Advisory portfolios',
  },
] as const;

const COMMODITY_ENTITLEMENT_FEATURES = [
  { code: 'commodity_enabled', name: 'Enable Auto Commodity Trader Domain', valueType: 'BOOLEAN' },
  { code: 'commodity_allow_paper', name: 'Allow Commodity Paper Simulation', valueType: 'BOOLEAN' },
  { code: 'commodity_allow_demo', name: 'Allow Approved Demo Broker Routing', valueType: 'BOOLEAN' },
  { code: 'commodity_allow_live', name: 'Allow Live MXV Member Account Routing (Gated)', valueType: 'BOOLEAN' },
  { code: 'commodity_max_accounts', name: 'Maximum Active Commodity Accounts', valueType: 'INTEGER' },
  { code: 'commodity_allowed_tiers', name: 'Authorized Capital Routing Tiers', valueType: 'JSON_ARRAY' },
  { code: 'commodity_allowed_product_groups', name: 'Authorized MXV Product Groups', valueType: 'JSON_ARRAY' },
] as const;

export async function seedCommodityDomain(pool: pg.Pool): Promise<CommoditySeedSummary> {
  return withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
    // 1. Seed additive RBAC permissions for Commodity domain
    const roleRes = await client.query<{ id: string; code: string }>(
      `SELECT id, code FROM public.roles WHERE code IN ('USER', 'ADMIN', 'SUPER_ADMIN')`,
    );
    const roleMap = new Map(roleRes.rows.map((r) => [r.code, r.id]));

    for (const p of COMMODITY_PERMISSIONS) {
      const pRes = await client.query<{ id: string }>(
        `INSERT INTO public.permissions (id, code, module, description)
         VALUES ($1, $2, $3, $4)
         ON CONFLICT (code) DO UPDATE
           SET module = EXCLUDED.module,
               description = EXCLUDED.description
         RETURNING id`,
        [uuidv7(), p.code, p.module, p.description],
      );
      const pid = pRes.rows[0]!.id;
      for (const rCode of ['SUPER_ADMIN', 'ADMIN'] as const) {
        const rid = roleMap.get(rCode);
        if (rid) {
          await client.query(
            `INSERT INTO public.role_permissions (role_id, permission_id) VALUES ($1, $2) ON CONFLICT DO NOTHING`,
            [rid, pid],
          );
        }
      }
      if (!p.code.startsWith('admin:') && roleMap.get('USER')) {
        await client.query(
          `INSERT INTO public.role_permissions (role_id, permission_id) VALUES ($1, $2) ON CONFLICT DO NOTHING`,
          [roleMap.get('USER')!, pid],
        );
      }
    }

    // 2. Seed additive Commodity entitlement features onto existing FREE / BASIC / PRO plans
    const featureIds = new Map<string, string>();
    for (const ef of COMMODITY_ENTITLEMENT_FEATURES) {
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

    const planRes = await client.query<{ id: string; code: string }>(
      `SELECT id, code FROM public.plans WHERE code IN ('FREE', 'BASIC', 'PRO')`,
    );
    const planMap = new Map(planRes.rows.map((p) => [p.code, p.id]));

    const planCmdtyMatrix: Record<
      'FREE' | 'BASIC' | 'PRO',
      Array<{ code: string; boolVal?: boolean; intVal?: number; jsonVal?: unknown }>
    > = {
      FREE: [
        { code: 'commodity_enabled', boolVal: true },
        { code: 'commodity_allow_paper', boolVal: true },
        { code: 'commodity_allow_demo', boolVal: true },
        { code: 'commodity_allow_live', boolVal: false },
        { code: 'commodity_max_accounts', intVal: 1 },
        { code: 'commodity_allowed_tiers', jsonVal: ['TIER_1_NANO_UNDER_200M'] },
        { code: 'commodity_allowed_product_groups', jsonVal: ['SILVER_NANO'] },
      ],
      BASIC: [
        { code: 'commodity_enabled', boolVal: true },
        { code: 'commodity_allow_paper', boolVal: true },
        { code: 'commodity_allow_demo', boolVal: true },
        { code: 'commodity_allow_live', boolVal: true },
        { code: 'commodity_max_accounts', intVal: 2 },
        {
          code: 'commodity_allowed_tiers',
          jsonVal: ['TIER_1_NANO_UNDER_200M', 'TIER_2_MICRO_MINI_200M_500M'],
        },
        {
          code: 'commodity_allowed_product_groups',
          jsonVal: ['SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI'],
        },
      ],
      PRO: [
        { code: 'commodity_enabled', boolVal: true },
        { code: 'commodity_allow_paper', boolVal: true },
        { code: 'commodity_allow_demo', boolVal: true },
        { code: 'commodity_allow_live', boolVal: true },
        { code: 'commodity_max_accounts', intVal: 5 },
        {
          code: 'commodity_allowed_tiers',
          jsonVal: [
            'TIER_1_NANO_UNDER_200M',
            'TIER_2_MICRO_MINI_200M_500M',
            'TIER_3_BESPOKE_OVER_500M',
          ],
        },
        {
          code: 'commodity_allowed_product_groups',
          jsonVal: ['SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI', 'SILVER_STD', 'BESPOKE_OTHER'],
        },
      ],
    };

    for (const pCode of ['FREE', 'BASIC', 'PRO'] as const) {
      const pid = planMap.get(pCode);
      if (!pid) continue;
      for (const item of planCmdtyMatrix[pCode]) {
        await client.query(
          `INSERT INTO public.entitlements (
             id, plan_id, feature_id, bool_value, int_value, json_value
           )
           VALUES ($1, $2, $3, $4, $5, $6::jsonb)
           ON CONFLICT (plan_id, feature_id) DO UPDATE
             SET bool_value = EXCLUDED.bool_value,
                 int_value = EXCLUDED.int_value,
                 json_value = EXCLUDED.json_value`,
          [
            uuidv7(),
            pid,
            featureIds.get(item.code)!,
            item.boolVal ?? null,
            item.intVal ?? null,
            item.jsonVal !== undefined ? JSON.stringify(item.jsonVal) : null,
          ],
        );
      }
    }

    // 3. Seed Brokers / Connector Providers
    const brokers = [
      {
        code: 'PAPER_SIM',
        name: 'MXV Silver & Commodity Paper Simulation Engine (MVP Default)',
        type: 'PAPER_SIM',
        status: 'PAPER_ONLY',
        caps: {
          market_data: true,
          historical_data: true,
          account_info: true,
          positions: true,
          place_order: true,
          modify_order: true,
          cancel_order: true,
          execution_reports: true,
          live_production_verified: false,
        },
      },
      {
        code: 'CQG_WEBAPI',
        name: 'CQG WebAPI (wss:// Protobuf — Gated on MXV Member & CQG ISV Approval)',
        type: 'CQG_WEBAPI',
        status: 'PAPER_ONLY',
        caps: {
          market_data: true,
          historical_data: true,
          account_info: true,
          positions: true,
          place_order: true,
          modify_order: true,
          cancel_order: true,
          execution_reports: true,
          max_cl_order_id_bytes: 64,
          order_rate_limit_per_sec: 10,
          live_production_verified: false,
          gate_status: 'BLOCKED_NEEDS_MEMBER_CONFIRMATION',
        },
      },
      {
        code: 'MXV_MEMBER_GW',
        name: 'MXV Trading Member Approved API Gateway (Gated on Partner Contract)',
        type: 'MEMBER_GATEWAY',
        status: 'PAPER_ONLY',
        caps: {
          market_data: false,
          historical_data: false,
          account_info: false,
          positions: false,
          place_order: false,
          modify_order: false,
          cancel_order: false,
          execution_reports: false,
          live_production_verified: false,
          gate_status: 'BLOCKED_NEEDS_MEMBER_CONFIRMATION',
        },
      },
    ] as const;

    const brokerIds = new Map<string, string>();
    for (const b of brokers) {
      const bRes = await client.query<{ id: string }>(
        `INSERT INTO public.commodity_brokers (
           id, provider_code, name, connector_type, capabilities_json, status, config_version
         )
         VALUES ($1, $2, $3, $4, $5::jsonb, $6, 1)
         ON CONFLICT (provider_code) DO UPDATE
           SET name = EXCLUDED.name,
               connector_type = EXCLUDED.connector_type,
               capabilities_json = EXCLUDED.capabilities_json
         RETURNING id`,
        [uuidv7(), b.code, b.name, b.type, JSON.stringify(b.caps), b.status],
      );
      brokerIds.set(b.code, bRes.rows[0]!.id);
    }

    const paperBrokerId = brokerIds.get('PAPER_SIM')!;

    // 4. Seed Silver-First MXV Candidate Instruments, Versioned Contract Specs & Sessions
    const instruments = [
      {
        providerInstrumentId: 'ACM:SI5COH27',
        symbol: 'SI5CO',
        contractMonthCode: 'SI5COH27',
        name: 'Bạc Nano ACM (100 troy oz — Trọng tâm vốn < 200tr VNĐ)',
        exchange: 'ACM',
        category: 'METALS',
        productGroup: 'SILVER_NANO',
        settlementType: 'CASH',
        expiry: '2027-03-29',
        fnd: '2027-02-26',
        mandatoryCloseAt: '2027-02-25T14:00:00Z',
        tickSize: '0.005000',
        tickValue: '0.5000',
        contractSize: '100.0000',
        unitLabel: 'troy_oz',
        initialMarginUsd: '350.00',
        effectiveInitialMarginVnd: '10857000',
        maintenanceMarginVnd: '9047500',
        feePerLotVnd: '95000',
        timezone: 'Asia/Ho_Chi_Minh',
        sessionDef: {
          winterHoursLocal: '05:00-04:00+1',
          dailyMaintenancePauseLocal: '04:00-05:00',
          tradingDays: ['MON', 'TUE', 'WED', 'THU', 'FRI'],
        },
      },
      {
        providerInstrumentId: 'COMEX:SILH27',
        symbol: 'SIL',
        contractMonthCode: 'SILH27',
        name: 'Bạc Micro COMEX (1.000 troy oz — Phân khúc 200–500tr VNĐ)',
        exchange: 'COMEX',
        category: 'METALS',
        productGroup: 'SILVER_MICRO',
        settlementType: 'PHYSICAL',
        expiry: '2027-03-29',
        fnd: '2027-02-26',
        mandatoryCloseAt: '2027-02-24T14:00:00Z',
        tickSize: '0.005000',
        tickValue: '5.0000',
        contractSize: '1000.0000',
        unitLabel: 'troy_oz',
        initialMarginUsd: '5800.00',
        effectiveInitialMarginVnd: '179916000',
        maintenanceMarginVnd: '149930000',
        feePerLotVnd: '320000',
        timezone: 'America/New_York',
        sessionDef: {
          globexHoursEt: '18:00-17:00+1',
          dailyMaintenancePauseEt: '17:00-18:00',
          tradingDays: ['SUN_PM', 'MON', 'TUE', 'WED', 'THU', 'FRI'],
        },
      },
      {
        providerInstrumentId: 'CBOT:XCH27',
        symbol: 'XC',
        contractMonthCode: 'XCH27',
        name: 'Ngô Mini CBOT (1.000 giạ — Phân khúc 200–500tr VNĐ)',
        exchange: 'CBOT',
        category: 'AGRICULTURE',
        productGroup: 'AGRI_MINI',
        settlementType: 'PHYSICAL',
        expiry: '2027-03-12',
        fnd: '2027-02-26',
        mandatoryCloseAt: '2027-02-24T14:00:00Z',
        tickSize: '0.125000',
        tickValue: '1.2500',
        contractSize: '1000.0000',
        unitLabel: 'bushels',
        initialMarginUsd: '500.00',
        effectiveInitialMarginVnd: '15510000',
        maintenanceMarginVnd: '12925000',
        feePerLotVnd: '150000',
        timezone: 'America/Chicago',
        sessionDef: {
          overnightCt: '19:00-07:45+1',
          daySessionCt: '08:30-13:20',
          tradingDays: ['MON', 'TUE', 'WED', 'THU', 'FRI'],
        },
      },
      {
        providerInstrumentId: 'CBOT:XBH27',
        symbol: 'XB',
        contractMonthCode: 'XBH27',
        name: 'Đậu tương Mini CBOT (1.000 giạ — Phân khúc 200–500tr VNĐ)',
        exchange: 'CBOT',
        category: 'AGRICULTURE',
        productGroup: 'AGRI_MINI',
        settlementType: 'PHYSICAL',
        expiry: '2027-03-12',
        fnd: '2027-02-26',
        mandatoryCloseAt: '2027-02-24T14:00:00Z',
        tickSize: '0.125000',
        tickValue: '1.2500',
        contractSize: '1000.0000',
        unitLabel: 'bushels',
        initialMarginUsd: '560.00',
        effectiveInitialMarginVnd: '17371200',
        maintenanceMarginVnd: '14476000',
        feePerLotVnd: '150000',
        timezone: 'America/Chicago',
        sessionDef: {
          overnightCt: '19:00-07:45+1',
          daySessionCt: '08:30-13:20',
          tradingDays: ['MON', 'TUE', 'WED', 'THU', 'FRI'],
        },
      },
      {
        providerInstrumentId: 'COMEX:SIEH27',
        symbol: 'SIE',
        contractMonthCode: 'SIEH27',
        name: 'Bạc Tiêu Chuẩn COMEX (5.000 troy oz — Chỉ dành cho Cố vấn > 500tr VNĐ)',
        exchange: 'COMEX',
        category: 'METALS',
        productGroup: 'SILVER_STD',
        settlementType: 'PHYSICAL',
        expiry: '2027-03-29',
        fnd: '2027-02-26',
        mandatoryCloseAt: '2027-02-24T14:00:00Z',
        tickSize: '0.005000',
        tickValue: '25.0000',
        contractSize: '5000.0000',
        unitLabel: 'troy_oz',
        initialMarginUsd: '29000.00',
        effectiveInitialMarginVnd: '899580000',
        maintenanceMarginVnd: '749650000',
        feePerLotVnd: '450000',
        timezone: 'America/New_York',
        sessionDef: {
          globexHoursEt: '18:00-17:00+1',
          dailyMaintenancePauseEt: '17:00-18:00',
          tradingDays: ['SUN_PM', 'MON', 'TUE', 'WED', 'THU', 'FRI'],
        },
      },
    ] as const;

    for (const inst of instruments) {
      const iRes = await client.query<{ id: string }>(
        `INSERT INTO public.commodity_instruments (
           id, broker_id, provider_instrument_id, symbol, contract_month_code,
           name, exchange, category, product_group, settlement_type, status
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'ACTIVE')
         ON CONFLICT (broker_id, provider_instrument_id) DO UPDATE
           SET name = EXCLUDED.name,
               product_group = EXCLUDED.product_group,
               settlement_type = EXCLUDED.settlement_type
         RETURNING id`,
        [
          uuidv7(),
          paperBrokerId,
          inst.providerInstrumentId,
          inst.symbol,
          inst.contractMonthCode,
          inst.name,
          inst.exchange,
          inst.category,
          inst.productGroup,
          inst.settlementType,
        ],
      );
      const instId = iRes.rows[0]!.id;

      await client.query(
        `INSERT INTO public.commodity_contract_specs (
           id, instrument_id, version, expiry, first_notice_date, mandatory_close_at,
           tick_size, tick_value, contract_size, unit_label, currency,
           initial_margin_exchange, mxv_margin_multiplier,
           effective_initial_margin_vnd, maintenance_margin_vnd,
           fee_per_lot_vnd, source_doc_ref, is_current
         )
         VALUES (
           $1, $2, 1, $3::date, $4::date, $5::timestamptz,
           $6, $7, $8, $9, 'USD',
           $10, '1.2000',
           $11, $12,
           $13, 'MXV_PAPER_BASELINE_SPEC_V1_NEEDS_MEMBER_CONFIRMATION', TRUE
         )
         ON CONFLICT (instrument_id, version) DO UPDATE
           SET effective_initial_margin_vnd = EXCLUDED.effective_initial_margin_vnd,
               maintenance_margin_vnd = EXCLUDED.maintenance_margin_vnd,
               mandatory_close_at = EXCLUDED.mandatory_close_at`,
        [
          uuidv7(),
          instId,
          inst.expiry,
          inst.fnd,
          inst.mandatoryCloseAt,
          inst.tickSize,
          inst.tickValue,
          inst.contractSize,
          inst.unitLabel,
          inst.initialMarginUsd,
          inst.effectiveInitialMarginVnd,
          inst.maintenanceMarginVnd,
          inst.feePerLotVnd,
        ],
      );

      const sessExist = await client.query(
        `SELECT 1 FROM public.commodity_trading_sessions WHERE instrument_id = $1 LIMIT 1`,
        [instId],
      );
      if (sessExist.rowCount === 0) {
        await client.query(
          `INSERT INTO public.commodity_trading_sessions (
             id, instrument_id, timezone, session_definition, holidays_json, effective_from
           )
           VALUES ($1, $2, $3, $4::jsonb, '["2027-01-01"]'::jsonb, '2026-01-01')`,
          [uuidv7(), instId, inst.timezone, JSON.stringify(inst.sessionDef)],
        );
      }
    }

    // 5. Seed Canonical 3-Tier Silver Capital Routing Policies (<200M / 200-500M / >500M VND)
    const tiers = [
      {
        tierCode: 'TIER_1_NANO_UNDER_200M',
        displayName: 'Tầng 1 (< 200 triệu VNĐ): Chỉ giao dịch Bạc Nano (SI5CO - 100 oz)',
        minVnd: '0',
        maxVnd: '199999999',
        hysteresisVnd: '10000000',
        allowedGroups: ['SILVER_NANO'],
        maxMarginUtilPct: '25.00',
        maxSingleContractMarginPct: '25.00',
        dynamicDownshift: true,
        requiresAdvisor: false,
      },
      {
        tierCode: 'TIER_2_MICRO_MINI_200M_500M',
        displayName:
          'Tầng 2 (200 – 500 triệu VNĐ): Bạc Micro (SIL) / Nông sản Mini (XC, XB) + Dynamic Nano Down-Shift',
        minVnd: '200000000',
        maxVnd: '500000000',
        hysteresisVnd: '10000000',
        allowedGroups: ['SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI'],
        maxMarginUtilPct: '40.00',
        maxSingleContractMarginPct: '35.00',
        dynamicDownshift: true,
        requiresAdvisor: false,
      },
      {
        tierCode: 'TIER_3_BESPOKE_OVER_500M',
        displayName: 'Tầng 3 (> 500 triệu VNĐ): Cố vấn Danh mục & Quản trị Rủi ro Riêng (Bespoke Advisory)',
        minVnd: '500000001',
        maxVnd: null,
        hysteresisVnd: '15000000',
        allowedGroups: ['SILVER_NANO', 'SILVER_MICRO', 'AGRI_MINI', 'SILVER_STD', 'BESPOKE_OTHER'],
        maxMarginUtilPct: '45.00',
        maxSingleContractMarginPct: '35.00',
        dynamicDownshift: true,
        requiresAdvisor: true,
      },
    ] as const;

    for (const t of tiers) {
      await client.query(
        `INSERT INTO public.commodity_capital_tier_policies (
           id, tier_code, display_name, policy_version,
           min_equity_vnd, max_equity_vnd, hysteresis_buffer_vnd,
           allowed_product_groups, max_margin_utilization_pct,
           max_single_contract_margin_pct, enable_dynamic_nano_downshift,
           requires_advisor_approval, is_active
         )
         VALUES ($1, $2, $3, 1, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, TRUE)
         ON CONFLICT (tier_code) DO UPDATE
           SET display_name = EXCLUDED.display_name,
               min_equity_vnd = EXCLUDED.min_equity_vnd,
               max_equity_vnd = EXCLUDED.max_equity_vnd,
               allowed_product_groups = EXCLUDED.allowed_product_groups,
               max_margin_utilization_pct = EXCLUDED.max_margin_utilization_pct,
               max_single_contract_margin_pct = EXCLUDED.max_single_contract_margin_pct,
               enable_dynamic_nano_downshift = EXCLUDED.enable_dynamic_nano_downshift,
               requires_advisor_approval = EXCLUDED.requires_advisor_approval`,
        [
          uuidv7(),
          t.tierCode,
          t.displayName,
          t.minVnd,
          t.maxVnd,
          t.hysteresisVnd,
          JSON.stringify(t.allowedGroups),
          t.maxMarginUtilPct,
          t.maxSingleContractMarginPct,
          t.dynamicDownshift,
          t.requiresAdvisor,
        ],
      );
    }

    // 6. Seed Baseline Silver Strategy & Governed Read-Only AI Regime Model
    const stratConfig = {
      timeframe: 'M15',
      emaFast: 9,
      emaMid: 21,
      emaTrend: 50,
      atrPeriod: 14,
      slAtrMultiplier: '1.8',
      tpAtrMultiplier: '2.7',
      sessionFilter: 'LONDON_COMEX_ACTIVE',
      blockMacroShockAtrMultiple: '2.5',
      preFndBlockHours: 24,
    };
    const stratChecksum = crypto
      .createHash('sha256')
      .update(JSON.stringify(stratConfig), 'utf8')
      .digest('hex');

    const sRes = await client.query<{ id: string }>(
      `INSERT INTO public.commodity_strategies (
         id, owner_id, code, name, target_product_group, status, domain
       )
       VALUES ($1, NULL, 'SILVER_SESSION_TREND_BREAKOUT_V1', 'Chiến lược Bạc MXV: Sóng Xu Hướng & Đột Phá Phiên Âu-Mỹ (SI5CO / SIL)', 'SILVER_NANO', 'ACTIVE', 'COMMODITY')
       ON CONFLICT (code) DO UPDATE
         SET name = EXCLUDED.name
       RETURNING id`,
      [uuidv7()],
    );
    await client.query(
      `INSERT INTO public.commodity_strategy_versions (id, strategy_id, version, config_json, checksum)
       VALUES ($1, $2, 1, $3::jsonb, $4)
       ON CONFLICT (strategy_id, version) DO UPDATE
         SET config_json = EXCLUDED.config_json,
             checksum = EXCLUDED.checksum`,
      [uuidv7(), sRes.rows[0]!.id, JSON.stringify(stratConfig), stratChecksum],
    );

    const modelHash = crypto
      .createHash('sha256')
      .update('SILVER_REGIME_CLASSIFIER_V1_DETERMINISTIC_WALK_FORWARD', 'utf8')
      .digest('hex');
    const mRes = await client.query<{ id: string }>(
      `INSERT INTO public.commodity_ai_models (
         id, model_name, version, model_scope, artifact_ref, artifact_sha256,
         dataset_lineage_json, status, evaluation_status
       )
       VALUES (
         $1, 'SILVER_REGIME_CLASSIFIER', '1.0.0', 'REGIME_DETECTION',
         'commodity_quant://ai/silver_regime_v1', $2,
         '{"dataset":"SILVER_PAPER_WALKFORWARD_V1","lookAheadBias":false,"autoDeployLive":false}'::jsonb,
         'PAPER_ONLY', 'EVALUATED'
       )
       ON CONFLICT (model_name, version) DO UPDATE
         SET evaluation_status = EXCLUDED.evaluation_status
       RETURNING id`,
      [uuidv7(), modelHash],
    );

    const evalExist = await client.query(
      `SELECT 1 FROM public.commodity_model_evaluations WHERE model_id = $1 LIMIT 1`,
      [mRes.rows[0]!.id],
    );
    if (evalExist.rowCount === 0) {
      await client.query(
        `INSERT INTO public.commodity_model_evaluations (id, model_id, dataset_id, metrics)
         VALUES ($1, $2, 'SILVER_WALKFORWARD_OOS_V1', '{"accuracy":0.71,"brierScore":0.184,"ece":0.041,"autoLiveAllowed":false}'::jsonb)`,
        [uuidv7(), mRes.rows[0]!.id],
      );
    }

    return {
      brokersCount: brokers.length,
      instrumentsCount: instruments.length,
      capitalTiersCount: tiers.length,
      strategiesCount: 1,
      aiModelsCount: 1,
      commodityEntitlementFeaturesCount: COMMODITY_ENTITLEMENT_FEATURES.length,
    };
  });
}
