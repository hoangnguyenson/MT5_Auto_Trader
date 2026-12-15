import crypto from 'node:crypto';
import pg from 'pg';
import { uuidv7 } from '../../db/schema/utils.ts';

export interface CompiledEntitlementSnapshot {
  snapshotId: string;
  userId: string;
  subscriptionId: string | null;
  entitlementVersion: number;
  effectiveStatus:
    | 'ACTIVE_TRIAL'
    | 'ACTIVE_PAID'
    | 'GRACE_PAST_DUE'
    | 'RESTRICTED_EXPIRED'
    | 'SUSPENDED';
  canExecuteNewTrades: boolean;
  allowDemoMt5: boolean;
  allowRealMt5: boolean;
  maxDemoMt5Accounts: number;
  maxRealMt5Accounts: number;
  maxActivatedDevices: number;
  maxExecutionAgents: number;
  maxLotSize: string | null;
  allowedStrategies: string[];
  allowedCategories: string[];
  allowAi18d: boolean;
  allowPropFirmShield: boolean;
  maxBacktestDays: number;
  supportTier: string;
  compiledFeatures: Record<string, unknown>;
  validFrom: Date;
  validUntil: Date | null;
}

function generateLicenseCode(): string {
  const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const bytes = crypto.randomBytes(12);
  let raw = '';
  for (const b of bytes) {
    raw += alphabet[b % alphabet.length];
  }
  return `APEX-${raw.slice(0, 4)}-${raw.slice(4, 8)}-${raw.slice(8, 12)}`;
}

/**
 * Compiles a versioned immutable entitlement snapshot inside an active tenant or privileged transaction
 * and synchronizes the customer's persistent primary license row, device activations, and MT5 account quotas.
 */
export async function recompileEntitlementsAndLicenseInsideTx(
  client: pg.PoolClient,
  userId: string,
  licenseEventType = 'ENTITLEMENT_SYNCED',
): Promise<CompiledEntitlementSnapshot> {
  const userRes = await client.query<{ status: string; entitlement_version: number }>(
    `SELECT status, entitlement_version
       FROM public.users
      WHERE id = $1
      FOR UPDATE`,
    [userId],
  );
  const userRow = userRes.rows[0];
  if (!userRow) {
    throw new Error(`User ${userId} not found during entitlement compilation`);
  }

  const nextVersion = userRow.entitlement_version + 1;

  // Locate current live ACTIVE or valid-grace PAST_DUE subscription
  const subRes = await client.query<{
    id: string;
    plan_id: string;
    plan_code: string;
    billing_model: string;
    status: string;
    current_period_end: Date;
    grace_period_ends_at: Date | null;
    interval_months: number | null;
  }>(
    `SELECT s.id, s.plan_id, p.code AS plan_code, s.billing_model, s.status,
            s.current_period_end, s.grace_period_ends_at, pp.interval_months
       FROM public.subscriptions s
       JOIN public.plans p ON p.id = s.plan_id
       LEFT JOIN public.plan_prices pp ON pp.id = s.plan_price_id
      WHERE s.user_id = $1
        AND (
          (s.status = 'ACTIVE' AND s.current_period_end > NOW())
          OR (s.status = 'PAST_DUE' AND s.grace_period_ends_at IS NOT NULL AND s.grace_period_ends_at > NOW())
        )
      ORDER BY s.updated_at DESC
      LIMIT 1`,
    [userId],
  );

  const liveSub = subRes.rows[0] ?? null;

  let effectiveStatus: CompiledEntitlementSnapshot['effectiveStatus'] = 'RESTRICTED_EXPIRED';
  let canExecuteNewTrades = false;
  let allowDemoMt5 = false;
  let allowRealMt5 = false;
  let maxDemoMt5Accounts = 0;
  let maxRealMt5Accounts = 0;
  let maxActivatedDevices = 0;
  let maxExecutionAgents = 0;
  let maxLotSize: string | null = '0.00';
  let allowedStrategies: string[] = [];
  let allowedCategories: string[] = [];
  let allowAi18d = false;
  let allowPropFirmShield = false;
  let maxBacktestDays = 0;
  let supportTier = 'NONE';
  const compiledFeatures: Record<string, unknown> = {};
  let validUntil: Date | null = null;

  if (userRow.status === 'SUSPENDED' || userRow.status === 'DEACTIVATED') {
    effectiveStatus = 'SUSPENDED';
  } else if (liveSub) {
    if (liveSub.status === 'PAST_DUE') {
      effectiveStatus = 'GRACE_PAST_DUE';
      validUntil = liveSub.grace_period_ends_at;
    } else if (liveSub.billing_model === 'TRIAL' || liveSub.plan_code === 'FREE') {
      effectiveStatus = 'ACTIVE_TRIAL';
      validUntil = liveSub.current_period_end;
    } else {
      effectiveStatus = 'ACTIVE_PAID';
      validUntil = liveSub.current_period_end;
    }

    const entRes = await client.query<{
      code: string;
      value_type: string;
      bool_value: boolean | null;
      int_value: number | null;
      decimal_value: string | null;
      json_value: unknown;
      string_value: string | null;
    }>(
      `SELECT ef.code, ef.value_type, e.bool_value, e.int_value,
              e.decimal_value, e.json_value, e.string_value
         FROM public.entitlements e
         JOIN public.entitlement_features ef ON ef.id = e.feature_id
        WHERE e.plan_id = $1`,
      [liveSub.plan_id],
    );

    for (const row of entRes.rows) {
      let val: unknown = null;
      switch (row.value_type) {
        case 'BOOLEAN':
          val = Boolean(row.bool_value);
          break;
        case 'INTEGER':
          val = Number(row.int_value ?? 0);
          break;
        case 'DECIMAL':
          val = row.decimal_value;
          break;
        case 'JSON':
        case 'JSON_ARRAY':
          val = row.json_value;
          break;
        case 'STRING':
          val = row.string_value ?? '';
          break;
      }
      compiledFeatures[row.code] = val;
    }

    const months = liveSub.interval_months ?? 1;
    if (liveSub.plan_code === 'BASIC') {
      if (months >= 12) {
        compiledFeatures.max_demo_mt5_accounts = 2;
        compiledFeatures.max_activated_devices = 2;
        compiledFeatures.max_execution_agents = 2;
        compiledFeatures.max_lot_size = '1.00';
      }
      if (months >= 6) {
        compiledFeatures.support_tier = 'PRIORITY';
      }
    } else if (liveSub.plan_code === 'PRO') {
      if (months === 6) {
        compiledFeatures.max_demo_mt5_accounts = 3;
        compiledFeatures.max_real_mt5_accounts = 4;
        compiledFeatures.max_activated_devices = 3;
        compiledFeatures.max_execution_agents = 3;
      } else if (months >= 12) {
        compiledFeatures.max_demo_mt5_accounts = 5;
        compiledFeatures.max_real_mt5_accounts = 5;
        compiledFeatures.max_activated_devices = 5;
        compiledFeatures.max_execution_agents = 5;
      }
    }

    canExecuteNewTrades = Boolean(compiledFeatures.can_execute_new_trades);
    allowDemoMt5 = Boolean(compiledFeatures.allow_demo_mt5);
    allowRealMt5 = Boolean(compiledFeatures.allow_real_mt5);
    maxDemoMt5Accounts = Number(compiledFeatures.max_demo_mt5_accounts ?? 0);
    maxRealMt5Accounts = Number(compiledFeatures.max_real_mt5_accounts ?? 0);
    maxActivatedDevices = Number(compiledFeatures.max_activated_devices ?? 0);
    maxExecutionAgents = Number(compiledFeatures.max_execution_agents ?? 0);
    maxLotSize =
      compiledFeatures.max_lot_size === null || compiledFeatures.max_lot_size === undefined
        ? null
        : String(compiledFeatures.max_lot_size);
    allowedStrategies = Array.isArray(compiledFeatures.allowed_strategies)
      ? (compiledFeatures.allowed_strategies as string[])
      : [];
    allowedCategories = Array.isArray(compiledFeatures.allowed_categories)
      ? (compiledFeatures.allowed_categories as string[])
      : [];
    allowAi18d = Boolean(compiledFeatures.allow_ai_18d);
    allowPropFirmShield = Boolean(compiledFeatures.allow_prop_firm_shield);
    maxBacktestDays = Number(compiledFeatures.max_backtest_days ?? 0);
    supportTier = String(compiledFeatures.support_tier ?? 'STANDARD');
  }

  await client.query(
    `UPDATE public.subscription_entitlement_snapshots
        SET is_current = FALSE,
            valid_until = COALESCE(valid_until, NOW())
      WHERE user_id = $1 AND is_current = TRUE`,
    [userId],
  );

  const snapshotId = uuidv7();
  const validFrom = new Date();

  await client.query(
    `INSERT INTO public.subscription_entitlement_snapshots (
       id, user_id, subscription_id, entitlement_version, effective_status,
       can_execute_new_trades, allow_demo_mt5, allow_real_mt5,
       max_demo_mt5_accounts, max_real_mt5_accounts,
       max_activated_devices, max_execution_agents, max_lot_size,
       allowed_strategies, allowed_categories,
       allow_ai_18d, allow_prop_firm_shield, max_backtest_days,
       support_tier, compiled_features, valid_from, valid_until, is_current
     )
     VALUES (
       $1, $2, $3, $4, $5,
       $6, $7, $8,
       $9, $10,
       $11, $12, $13,
       $14::jsonb, $15::jsonb,
       $16, $17, $18,
       $19, $20::jsonb, $21, $22, TRUE
     )`,
    [
      snapshotId,
      userId,
      liveSub?.id ?? null,
      nextVersion,
      effectiveStatus,
      canExecuteNewTrades,
      allowDemoMt5,
      allowRealMt5,
      maxDemoMt5Accounts,
      maxRealMt5Accounts,
      maxActivatedDevices,
      maxExecutionAgents,
      maxLotSize,
      JSON.stringify(allowedStrategies),
      JSON.stringify(allowedCategories),
      allowAi18d,
      allowPropFirmShield,
      maxBacktestDays,
      supportTier,
      JSON.stringify(compiledFeatures),
      validFrom,
      validUntil,
    ],
  );

  await client.query(`UPDATE public.users SET entitlement_version = $2 WHERE id = $1`, [
    userId,
    nextVersion,
  ]);

  // Synchronize persistent primary license row (`licenses` survives renewals & plan upgrades!)
  const existingLicRes = await client.query<{
    id: string;
    status: string;
    max_devices: number;
    expires_at: Date;
  }>(
    `SELECT id, status, max_devices, expires_at
       FROM public.licenses
      WHERE user_id = $1 AND is_primary = TRUE
      FOR UPDATE`,
    [userId],
  );

  const existingLic = existingLicRes.rows[0] ?? null;
  const targetLicenseStatus =
    existingLic?.status === 'REVOKED'
      ? 'REVOKED'
      : effectiveStatus === 'SUSPENDED'
        ? 'SUSPENDED'
        : canExecuteNewTrades
          ? 'ACTIVE'
          : 'EXPIRED';
  const targetExpiresAt = validUntil ?? existingLic?.expires_at ?? new Date();
  // Preserve last positive max_devices on license during temporary expiry so device bindings survive renewal (Rule 6 / HIGH-T06-02)
  const persistedLicenseMaxDevices =
    liveSub !== null ? maxActivatedDevices : (existingLic?.max_devices ?? 1);

  if (!existingLic) {
    if (liveSub) {
      const licId = uuidv7();
      let inserted = false;
      for (let attempt = 0; attempt < 5 && !inserted; attempt += 1) {
        await client.query('SAVEPOINT sp_lic_code');
        try {
          await client.query(
            `INSERT INTO public.licenses (
               id, user_id, current_subscription_id, license_code, is_primary,
               status, max_devices, expires_at
             )
             VALUES ($1, $2, $3, $4, TRUE, $5, $6, $7)`,
            [
              licId,
              userId,
              liveSub.id,
              generateLicenseCode(),
              targetLicenseStatus,
              maxActivatedDevices,
              targetExpiresAt,
            ],
          );
          await client.query('RELEASE SAVEPOINT sp_lic_code');
          inserted = true;
        } catch (err: unknown) {
          await client.query('ROLLBACK TO SAVEPOINT sp_lic_code');
          if ((err as { code?: string }).code !== '23505') {
            throw err;
          }
        }
      }
      await client.query(
        `INSERT INTO public.license_events (
           id, license_id, user_id, subscription_id, event_type, from_status, to_status, metadata
         )
         VALUES ($1, $2, $3, $4, 'LICENSE_ISSUED', NULL, $5, $6::jsonb)`,
        [
          uuidv7(),
          licId,
          userId,
          liveSub.id,
          targetLicenseStatus,
          JSON.stringify({ maxDevices: maxActivatedDevices, entitlementVersion: nextVersion }),
        ],
      );
    }
  } else {
    await client.query(
      `UPDATE public.licenses
          SET current_subscription_id = COALESCE($2, current_subscription_id),
              status = $3,
              max_devices = $4,
              expires_at = $5
        WHERE id = $1`,
      [
        existingLic.id,
        liveSub?.id ?? null,
        targetLicenseStatus,
        persistedLicenseMaxDevices,
        targetExpiresAt,
      ],
    );

    // On active plan downgrade (liveSub !== null), deactivate ONLY excess devices above the new positive quota,
    // revoke their device_sessions, and log device_events — NEVER wipe bindings on temporary expiry (HIGH-T06-02)!
    if (liveSub !== null && maxActivatedDevices > 0) {
      const deactivatedRes = await client.query<{ device_id: string }>(
        `WITH excess AS (
           SELECT id
             FROM public.license_activations
            WHERE license_id = $1 AND status = 'ACTIVE'
            ORDER BY last_revalidated_at DESC, activated_at DESC
            OFFSET $2
         )
         UPDATE public.license_activations la
            SET status = 'DEACTIVATED',
                deactivated_at = NOW(),
                termination_reason = 'QUOTA_REDUCED_ON_DOWNGRADE'
           FROM excess
          WHERE la.id = excess.id
          RETURNING la.device_id`,
        [existingLic.id, maxActivatedDevices],
      );

      for (const row of deactivatedRes.rows) {
        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'QUOTA_REDUCED_ON_DOWNGRADE'
            WHERE user_id = $1 AND device_id = $2 AND revoked_at IS NULL`,
          [userId, row.device_id],
        );
        await client.query(
          `UPDATE public.trading_configurations tc
              SET auto_trade_enabled = FALSE
             FROM public.mt5_accounts m
            WHERE tc.mt5_account_id = m.id
              AND m.user_id = $1
              AND m.device_id = $2`,
          [userId, row.device_id],
        );
        await client.query(
          `UPDATE public.mt5_accounts
              SET connection_state = 'OFFLINE',
                  device_id = NULL,
                  agent_id = NULL
            WHERE user_id = $1 AND device_id = $2 AND status <> 'UNBOUND'`,
          [userId, row.device_id],
        );
        await client.query(
          `INSERT INTO public.device_events (
             id, device_id, user_id, license_id, event_type, metadata
           )
           VALUES ($1, $2, $3, $4, 'QUOTA_REDUCED_ON_DOWNGRADE', $5::jsonb)`,
          [
            uuidv7(),
            row.device_id,
            userId,
            existingLic.id,
            JSON.stringify({ newMaxDevices: maxActivatedDevices }),
          ],
        );
      }
    }

    await client.query(
      `INSERT INTO public.license_events (
         id, license_id, user_id, subscription_id, event_type, from_status, to_status, metadata
       )
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)`,
      [
        uuidv7(),
        existingLic.id,
        userId,
        liveSub?.id ?? null,
        licenseEventType,
        existingLic.status,
        targetLicenseStatus,
        JSON.stringify({
          maxDevices: persistedLicenseMaxDevices,
          effectiveMaxDevices: maxActivatedDevices,
          entitlementVersion: nextVersion,
        }),
      ],
    );
  }

  // Revoke active device_sessions on account suspension or full refund revocation (HIGH-T06-02)
  if (effectiveStatus === 'SUSPENDED' || licenseEventType === 'REFUND_REVOKED') {
    await client.query(
      `UPDATE public.device_sessions
          SET revoked_at = NOW(),
              revoke_reason = $2
        WHERE user_id = $1 AND revoked_at IS NULL`,
      [userId, effectiveStatus === 'SUSPENDED' ? 'ACCOUNT_SUSPENDED' : 'REFUND_REVOKED'],
    );
  }

  // Enforce MT5 account quota reduction (ACTIVE -> SUSPENDED_QUOTA) on active plan downgrade (MED-03 / HIGH-T06-02)
  if (liveSub !== null) {
    const allowedReal = allowRealMt5 ? maxRealMt5Accounts : 0;
    const allowedDemo = allowDemoMt5 ? maxDemoMt5Accounts : 0;

    await client.query(
      `WITH excess_real AS (
         SELECT id
           FROM public.mt5_accounts
          WHERE user_id = $1 AND account_mode = 'REAL' AND status = 'ACTIVE'
          ORDER BY last_synced_at DESC NULLS LAST, created_at DESC
          OFFSET $2
       )
       UPDATE public.mt5_accounts m
          SET status = 'SUSPENDED_QUOTA'
         FROM excess_real
        WHERE m.id = excess_real.id`,
      [userId, allowedReal],
    );

    await client.query(
      `WITH excess_demo AS (
         SELECT id
           FROM public.mt5_accounts
          WHERE user_id = $1 AND account_mode = 'DEMO' AND status = 'ACTIVE'
          ORDER BY last_synced_at DESC NULLS LAST, created_at DESC
          OFFSET $2
       )
       UPDATE public.mt5_accounts m
          SET status = 'SUSPENDED_QUOTA'
         FROM excess_demo
        WHERE m.id = excess_demo.id`,
      [userId, allowedDemo],
    );
  }

  return {
    snapshotId,
    userId,
    subscriptionId: liveSub?.id ?? null,
    entitlementVersion: nextVersion,
    effectiveStatus,
    canExecuteNewTrades,
    allowDemoMt5,
    allowRealMt5,
    maxDemoMt5Accounts,
    maxRealMt5Accounts,
    maxActivatedDevices,
    maxExecutionAgents,
    maxLotSize,
    allowedStrategies,
    allowedCategories,
    allowAi18d,
    allowPropFirmShield,
    maxBacktestDays,
    supportTier,
    compiledFeatures,
    validFrom,
    validUntil,
  };
}

/**
 * Lazily checks wall-clock expiry on any overdue ACTIVE or PAST_DUE subscription for `userId`
 * inside a tenant transaction and immediately transitions + recompiles `RESTRICTED_EXPIRED`
 * so stale `can_execute_new_trades = true` snapshots are never returned between sweeper runs (MED-T06-01).
 */
export async function enforceWallClockSubscriptionExpiryInsideTx(
  client: pg.PoolClient,
  userId: string,
): Promise<boolean> {
  const overdueRes = await client.query<{
    id: string;
    status: string;
    current_period_end: Date;
  }>(
    `SELECT id, status, current_period_end
       FROM public.subscriptions
      WHERE user_id = $1
        AND (
          (status = 'ACTIVE' AND current_period_end <= NOW())
          OR (status = 'PAST_DUE' AND (grace_period_ends_at IS NULL OR grace_period_ends_at <= NOW()))
        )
      FOR UPDATE`,
    [userId],
  );

  if (overdueRes.rowCount === 0) {
    return false;
  }

  for (const sub of overdueRes.rows) {
    await client.query(
      `UPDATE public.subscriptions
          SET status = 'EXPIRED',
              auto_renew_authorized = FALSE,
              expired_at = COALESCE(expired_at, NOW())
        WHERE id = $1`,
      [sub.id],
    );
    await client.query(
      `INSERT INTO public.subscription_events (
         id, subscription_id, user_id, event_type, from_status, to_status,
         period_end_before, period_end_after
       )
       VALUES ($1, $2, $3, 'SUBSCRIPTION_EXPIRED_WALLCLOCK', $4, 'EXPIRED', $5, $5)`,
      [uuidv7(), sub.id, userId, sub.status, sub.current_period_end],
    );
  }

  await recompileEntitlementsAndLicenseInsideTx(client, userId, 'SUBSCRIPTION_EXPIRED');
  return true;
}
