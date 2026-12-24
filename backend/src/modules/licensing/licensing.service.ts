import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { globalRateLimiter } from '../../common/rate_limit.ts';
import { appendAuditLog } from '../../db/audit.ts';
import {
  type PrivilegedActorRole,
  withLookupBootstrapContext,
  withPrivilegedContext,
  withTenantContext,
} from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import {
  type EntitlementLeasePayload,
  type SignedEntitlementLease,
  generateOpaqueToken,
  getServerEd25519PublicKeyPem,
  parseAndFingerprintEd25519PublicKeyPem,
  sha256Hex,
  signDeviceAccessJwt,
  signEntitlementLease,
  verifyEd25519DeviceSignature,
} from '../../security/crypto.ts';
import {
  DEFAULT_GLOBAL_TRADING_SAFETY_POLICY,
  type GlobalTradingSafetyPolicy,
  getGlobalTradingSafetyPolicy,
} from '../admin/safety_policy.ts';
import { enforceWallClockSubscriptionExpiryInsideTx } from '../entitlements/entitlement.service.ts';

const ENROLL_CLOCK_TOLERANCE_MS = 60_000;
const ENROLL_NONCE_TTL_MS = 180_000;
const MAX_DEVICE_REPLACEMENTS_PER_MONTH = 5;
const DEVICE_REFRESH_TOKEN_TTL_MS = 30 * 24 * 60 * 60 * 1000;
const LEASE_TTL_MS = 15 * 60_000;
const OFFLINE_GRACE_MAX_MS = 2 * 60 * 60_000;

export interface RequestMeta {
  ipAddress: string;
  userAgent: string;
  requestId: string;
}

export interface ActivateDeviceInput {
  deviceLabel: string;
  devicePublicKeyPem: string;
  hwidSignalHash: string;
  osVersion: string;
  agentVersion: string;
  proofTimestampMs: number;
  proofNonce: string;
  proofSignatureEd25519: string;
  replaceDeviceId?: string;
}

export function buildEnrollmentProofMessage(params: {
  userId: string;
  publicKeyFingerprint: string;
  hwidSignalHash: string;
  proofTimestampMs: number;
  proofNonce: string;
}): string {
  return [
    'ENROLL',
    params.userId,
    params.publicKeyFingerprint.toLowerCase(),
    params.hwidSignalHash.toLowerCase(),
    String(params.proofTimestampMs),
    params.proofNonce,
  ].join('\n');
}

export async function issueSignedEntitlementLeaseInsideTx(
  client: pg.PoolClient,
  userId: string,
  deviceId: string,
  globalSafety: GlobalTradingSafetyPolicy = DEFAULT_GLOBAL_TRADING_SAFETY_POLICY,
): Promise<{
  signedLease: SignedEntitlementLease;
  licenseId: string;
  licenseCode: string;
  licenseStatus: string;
  canExecuteNewTrades: boolean;
}> {
  // Enforce zero-lag wall-clock subscription expiry before minting any lease (INFO-T06-01)
  await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

  const userRes = await client.query<{ status: string; entitlement_version: number }>(
    `SELECT status, entitlement_version FROM public.users WHERE id = $1`,
    [userId],
  );
  const userRow = userRes.rows[0];
  if (!userRow) {
    throw new AppError(404, 'USER_NOT_FOUND', 'Customer account not found.');
  }

  const licRes = await client.query<{
    id: string;
    license_code: string;
    status: string;
    max_devices: number;
    expires_at: Date;
  }>(
    `SELECT id, license_code, status, max_devices, expires_at
       FROM public.licenses
      WHERE user_id = $1 AND is_primary = TRUE
      LIMIT 1`,
    [userId],
  );
  const lic = licRes.rows[0];
  if (!lic) {
    throw new AppError(
      404,
      'LICENSE_NOT_FOUND',
      'No software license exists for this account. Activate a trial or subscription plan first.',
    );
  }

  const devActRes = await client.query<{
    device_status: string;
    activation_status: string | null;
  }>(
    `SELECT d.status AS device_status,
            la.status AS activation_status
       FROM public.devices d
       LEFT JOIN public.license_activations la
              ON la.device_id = d.id AND la.license_id = $2 AND la.status = 'ACTIVE'
      WHERE d.id = $1 AND d.user_id = $3`,
    [deviceId, lic.id, userId],
  );
  const devAct = devActRes.rows[0];

  const snapRes = await client.query<{
    entitlement_version: number;
    effective_status: string;
    can_execute_new_trades: boolean;
    allow_demo_mt5: boolean;
    allow_real_mt5: boolean;
    max_demo_mt5_accounts: number;
    max_real_mt5_accounts: number;
    max_activated_devices: number;
    max_execution_agents: number;
    max_lot_size: string | null;
    allowed_strategies: string[];
    allowed_categories: string[];
    allow_ai_18d: boolean;
    allow_prop_firm_shield: boolean;
    compiled_features: Record<string, unknown>;
    valid_until: Date | null;
  }>(
    `SELECT entitlement_version, effective_status, can_execute_new_trades,
            allow_demo_mt5, allow_real_mt5, max_demo_mt5_accounts, max_real_mt5_accounts,
            max_activated_devices, max_execution_agents, max_lot_size,
            allowed_strategies, allowed_categories, allow_ai_18d,
            allow_prop_firm_shield, compiled_features, valid_until
       FROM public.subscription_entitlement_snapshots
      WHERE user_id = $1 AND is_current = TRUE
      LIMIT 1`,
    [userId],
  );
  const snap = snapRes.rows[0];

  const now = new Date();
  const nowMs = now.getTime();
  const subOrLicExpiryMs = snap?.valid_until
    ? Math.min(snap.valid_until.getTime(), lic.expires_at.getTime())
    : lic.expires_at.getTime();

  const isDeviceAndLicActive =
    userRow.status === 'ACTIVE' &&
    lic.status === 'ACTIVE' &&
    lic.expires_at.getTime() > nowMs &&
    devAct?.device_status === 'ACTIVE' &&
    devAct?.activation_status === 'ACTIVE';

  const snapshotAllowsTrades = Boolean(isDeviceAndLicActive && snap?.can_execute_new_trades);
  const canExecute = Boolean(snapshotAllowsTrades && globalSafety.globalTradingEnabled);
  const effectiveStatus = !isDeviceAndLicActive
    ? lic.status === 'REVOKED' || devAct?.device_status === 'REVOKED'
      ? 'REVOKED'
      : userRow.status !== 'ACTIVE'
        ? 'SUSPENDED'
        : 'RESTRICTED_EXPIRED'
    : snapshotAllowsTrades && !globalSafety.globalTradingEnabled
      ? 'GLOBAL_SAFETY_HALTED'
      : (snap?.effective_status ?? 'RESTRICTED_EXPIRED');

  const leaseExpiresAt = canExecute
    ? new Date(Math.min(subOrLicExpiryMs, nowMs + LEASE_TTL_MS))
    : new Date(nowMs + 60_000);

  // Offline grace strictly bounded by min(subExpiresAt, now + 2h) and zeroed immediately if !canExecute
  const offlineGraceExpiresAt = canExecute
    ? new Date(Math.min(subOrLicExpiryMs, nowMs + OFFLINE_GRACE_MAX_MS))
    : now;

  const rawPlanMaxLot =
    snap?.max_lot_size !== null && snap?.max_lot_size !== undefined
      ? Number(snap.max_lot_size)
      : null;
  const clampedMaxLotSize = !canExecute
    ? '0.00'
    : rawPlanMaxLot !== null && rawPlanMaxLot > 0
      ? Math.min(rawPlanMaxLot, globalSafety.maxLotCapCeiling).toFixed(2)
      : globalSafety.maxLotCapCeiling.toFixed(2);

  const cf = snap?.compiled_features ?? {};
  const liveGateApproved =
    String(process.env.COMMODITY_LIVE_TRADING_APPROVED ?? '').toLowerCase() === 'true';

  const payload: EntitlementLeasePayload = {
    leaseId: uuidv7(),
    iss: 'apex-sniper-saas',
    userId,
    licenseId: lic.id,
    licenseCode: lic.license_code,
    deviceId,
    entitlementVersion: snap?.entitlement_version ?? userRow.entitlement_version,
    effectiveStatus,
    canExecuteNewTrades: canExecute,
    allowDemoMt5: canExecute ? Boolean(snap?.allow_demo_mt5) : false,
    allowRealMt5: canExecute ? Boolean(snap?.allow_real_mt5) : false,
    maxDemoMt5Accounts: canExecute ? Number(snap?.max_demo_mt5_accounts ?? 0) : 0,
    maxRealMt5Accounts: canExecute ? Number(snap?.max_real_mt5_accounts ?? 0) : 0,
    maxActivatedDevices: canExecute ? Number(snap?.max_activated_devices ?? 0) : 0,
    maxExecutionAgents: canExecute ? Number(snap?.max_execution_agents ?? 0) : 0,
    maxLotSize: clampedMaxLotSize,
    allowedStrategies: canExecute ? (snap?.allowed_strategies ?? []) : [],
    allowedCategories: canExecute ? (snap?.allowed_categories ?? []) : [],
    allowAi18d: canExecute ? Boolean(snap?.allow_ai_18d) : false,
    allowPropFirmShield: canExecute ? Boolean(snap?.allow_prop_firm_shield) : false,
    ...(cf.commodity_enabled !== undefined
      ? {
          commodity: {
            enabled: Boolean(canExecute && cf.commodity_enabled),
            allowPaper: Boolean(canExecute && cf.commodity_allow_paper),
            allowDemo: Boolean(canExecute && cf.commodity_allow_demo),
            allowLive: Boolean(canExecute && cf.commodity_allow_live && liveGateApproved),
            maxCommodityAccounts: canExecute ? Number(cf.commodity_max_accounts ?? 0) : 0,
            allowedCapitalTiers:
              canExecute && Array.isArray(cf.commodity_allowed_tiers)
                ? (cf.commodity_allowed_tiers as string[])
                : [],
            allowedProductGroups:
              canExecute && Array.isArray(cf.commodity_allowed_product_groups)
                ? (cf.commodity_allowed_product_groups as string[])
                : [],
          },
        }
      : {}),
    issuedAt: now.toISOString(),
    leaseExpiresAt: leaseExpiresAt.toISOString(),
    offlineGraceExpiresAt: offlineGraceExpiresAt.toISOString(),
  };

  return {
    signedLease: signEntitlementLease(payload),
    licenseId: lic.id,
    licenseCode: lic.license_code,
    licenseStatus: lic.status,
    canExecuteNewTrades: canExecute,
  };
}

export class LicensingService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  public async getMyLicenseOverview(userId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

      const licRes = await client.query(
        `SELECT id, current_subscription_id, license_code, is_primary, status,
                max_devices, device_replacements_used_month, replacement_window_month,
                revoked_at, revoked_reason, expires_at, last_validated_at, created_at
           FROM public.licenses
          WHERE user_id = $1 AND is_primary = TRUE
          LIMIT 1`,
        [userId],
      );

      const devicesRes = await client.query(
        `SELECT d.id, d.device_label, d.public_key_fingerprint, d.os_version,
                d.status AS device_status, d.last_ip, d.last_seen_at,
                d.deactivated_at, d.revoked_at, d.created_at,
                la.id AS activation_id, la.status AS activation_status,
                la.activated_at, la.last_revalidated_at, la.termination_reason,
                a.id AS agent_id, a.agent_version, a.status AS agent_status,
                a.mt5_terminal_running, a.broker_connected, a.algo_trading_enabled,
                a.last_heartbeat_at
           FROM public.devices d
           LEFT JOIN LATERAL (
             SELECT id, status, activated_at, last_revalidated_at, termination_reason
               FROM public.license_activations
              WHERE device_id = d.id AND user_id = $1
              ORDER BY CASE WHEN status = 'ACTIVE' THEN 0 ELSE 1 END ASC, updated_at DESC
              LIMIT 1
           ) la ON TRUE
           LEFT JOIN public.agents a
                  ON a.device_id = d.id AND a.agent_instance_key = 'primary'
          WHERE d.user_id = $1
          ORDER BY d.updated_at DESC`,
        [userId],
      );

      const licEventsRes = await client.query(
        `SELECT id, license_id, subscription_id, event_type, from_status, to_status, metadata, created_at
           FROM public.license_events
          WHERE user_id = $1
          ORDER BY created_at DESC
          LIMIT 50`,
        [userId],
      );

      const devEventsRes = await client.query(
        `SELECT id, device_id, license_id, event_type, ip_address, metadata, created_at
           FROM public.device_events
          WHERE user_id = $1
          ORDER BY created_at DESC
          LIMIT 50`,
        [userId],
      );

      return {
        license: licRes.rows[0] ?? null,
        devices: devicesRes.rows,
        licenseEvents: licEventsRes.rows,
        deviceEvents: devEventsRes.rows,
        maxReplacementsPerMonth: MAX_DEVICE_REPLACEMENTS_PER_MONTH,
        serverEd25519PublicKey: getServerEd25519PublicKeyPem(),
      };
    });
  }

  public async activateDevice(userId: string, input: ActivateDeviceInput, meta: RequestMeta) {
    const nowMs = Date.now();
    if (Math.abs(nowMs - input.proofTimestampMs) > ENROLL_CLOCK_TOLERANCE_MS) {
      throw new AppError(
        401,
        'CLOCK_SKEW_EXCEEDED',
        'Enrollment signature timestamp is outside the 60-second clock window.',
        { serverTimeIso: new Date(nowMs).toISOString() },
      );
    }

    const { normalizedPem, fingerprintSha256 } = parseAndFingerprintEd25519PublicKeyPem(
      input.devicePublicKeyPem,
    );

    if (
      !globalRateLimiter.consumeNonceOnce(
        `enroll:${fingerprintSha256}:${input.proofNonce}`,
        ENROLL_NONCE_TTL_MS,
      )
    ) {
      throw new AppError(409, 'REPLAY_DETECTED', 'Enrollment proof nonce has already been used.');
    }

    const canonicalMsg = buildEnrollmentProofMessage({
      userId,
      publicKeyFingerprint: fingerprintSha256,
      hwidSignalHash: input.hwidSignalHash,
      proofTimestampMs: input.proofTimestampMs,
      proofNonce: input.proofNonce,
    });

    if (
      !verifyEd25519DeviceSignature({
        publicKeyPem: normalizedPem,
        canonicalMessage: canonicalMsg,
        signatureBase64: input.proofSignatureEd25519,
      })
    ) {
      throw new AppError(
        401,
        'INVALID_DEVICE_POP_SIGNATURE',
        'Device Ed25519 Proof-of-Possession signature verification failed.',
      );
    }

    // Cross-tenant anti-cloning check: ensure this Ed25519 public key is not registered to another customer!
    const existingOwner = await withLookupBootstrapContext(this.pool, async ({ client }) => {
      const res = await client.query<{ device_id: string; user_id: string; status: string }>(
        `SELECT * FROM public.fn_resolve_device_tenant(NULL, $1)`,
        [fingerprintSha256],
      );
      return res.rows[0] ?? null;
    });

    if (existingOwner && existingOwner.user_id !== userId) {
      throw new AppError(
        409,
        'DEVICE_KEY_BOUND_TO_OTHER_TENANT',
        'Device cryptographic keypair is already bound to another account.',
      );
    }

    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

      const userRes = await client.query<{ status: string; entitlement_version: number }>(
        `SELECT status, entitlement_version FROM public.users WHERE id = $1 FOR UPDATE`,
        [userId],
      );
      const user = userRes.rows[0];
      if (!user || user.status !== 'ACTIVE') {
        throw new AppError(403, 'ACCOUNT_INACTIVE', 'Account is not active.');
      }

      const licRes = await client.query<{
        id: string;
        license_code: string;
        status: string;
        max_devices: number;
        device_replacements_used_month: number;
        replacement_window_month: string | null;
        expires_at: Date;
      }>(
        `SELECT id, license_code, status, max_devices,
                device_replacements_used_month, replacement_window_month, expires_at
           FROM public.licenses
          WHERE user_id = $1 AND is_primary = TRUE
          FOR UPDATE`,
        [userId],
      );
      const lic = licRes.rows[0];
      if (!lic) {
        throw new AppError(
          404,
          'LICENSE_NOT_FOUND',
          'No license found. Please activate your 7-day Free Trial or purchase a subscription plan.',
        );
      }
      if (lic.status === 'REVOKED') {
        throw new AppError(
          403,
          'LICENSE_REVOKED',
          'Software license has been administratively revoked.',
        );
      }
      if (lic.status !== 'ACTIVE' || lic.expires_at.getTime() <= Date.now()) {
        throw new AppError(
          403,
          'LICENSE_EXPIRED_OR_INACTIVE',
          'Software license is expired or inactive. Renew your subscription to activate devices.',
        );
      }

      // Check if device keypair already exists under this tenant
      const devCheck = await client.query<{ id: string; status: string }>(
        `SELECT id, status FROM public.devices
          WHERE user_id = $1 AND public_key_fingerprint = $2
          FOR UPDATE`,
        [userId, fingerprintSha256],
      );
      const existingDev = devCheck.rows[0] ?? null;
      if (existingDev?.status === 'REVOKED') {
        throw new AppError(
          403,
          'DEVICE_REVOKED_KEY_REUSE_DENIED',
          'This device keypair was revoked and cannot be reactivated.',
        );
      }

      // Optional self-service device replacement (bounded to 5 per UTC month)
      if (input.replaceDeviceId) {
        if (existingDev && existingDev.id === input.replaceDeviceId) {
          throw new AppError(
            400,
            'INVALID_DEVICE_REPLACEMENT_TARGET',
            'Cannot replace a device with itself.',
          );
        }

        const oldActRes = await client.query<{ id: string }>(
          `SELECT id FROM public.license_activations
            WHERE license_id = $1 AND device_id = $2 AND user_id = $3 AND status = 'ACTIVE'
            FOR UPDATE`,
          [lic.id, input.replaceDeviceId, userId],
        );
        if (oldActRes.rowCount === 0) {
          throw new AppError(
            404,
            'REPLACE_TARGET_DEVICE_NOT_ACTIVE',
            'Target device to replace does not have an active license slot.',
          );
        }

        const currentMonth = new Date().toISOString().slice(0, 7);
        const usedThisMonth =
          lic.replacement_window_month === currentMonth ? lic.device_replacements_used_month : 0;

        if (usedThisMonth >= MAX_DEVICE_REPLACEMENTS_PER_MONTH) {
          throw new AppError(
            429,
            'DEVICE_REPLACEMENT_QUOTA_EXCEEDED',
            `Monthly self-service device replacement limit (${MAX_DEVICE_REPLACEMENTS_PER_MONTH}/month) reached.`,
          );
        }

        await client.query(
          `UPDATE public.license_activations
              SET status = 'DEACTIVATED',
                  deactivated_at = NOW(),
                  termination_reason = 'USER_DEVICE_REPLACED'
            WHERE id = $1`,
          [oldActRes.rows[0]!.id],
        );
        await client.query(
          `UPDATE public.devices
              SET status = 'DEACTIVATED',
                  deactivated_at = NOW()
            WHERE id = $1 AND user_id = $2`,
          [input.replaceDeviceId, userId],
        );
        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'USER_DEVICE_REPLACED'
            WHERE device_id = $1 AND user_id = $2 AND revoked_at IS NULL`,
          [input.replaceDeviceId, userId],
        );
        await client.query(
          `UPDATE public.agents
              SET status = 'OFFLINE'
            WHERE device_id = $1 AND user_id = $2`,
          [input.replaceDeviceId, userId],
        );
        await client.query(
          `UPDATE public.trading_configurations tc
              SET auto_trade_enabled = FALSE
             FROM public.mt5_accounts m
            WHERE tc.mt5_account_id = m.id
              AND m.user_id = $2
              AND m.device_id = $1`,
          [input.replaceDeviceId, userId],
        );
        await client.query(
          `UPDATE public.mt5_accounts
              SET connection_state = 'OFFLINE',
                  device_id = NULL,
                  agent_id = NULL
            WHERE device_id = $1 AND user_id = $2 AND status <> 'UNBOUND'`,
          [input.replaceDeviceId, userId],
        );
        await client.query(
          `UPDATE public.licenses
              SET device_replacements_used_month = $2,
                  replacement_window_month = $3
            WHERE id = $1`,
          [lic.id, usedThisMonth + 1, currentMonth],
        );
        await client.query(
          `INSERT INTO public.device_events (id, device_id, user_id, license_id, event_type, ip_address, metadata)
           VALUES ($1, $2, $3, $4, 'USER_DEVICE_REPLACED', $5, $6::jsonb)`,
          [
            uuidv7(),
            input.replaceDeviceId,
            userId,
            lic.id,
            meta.ipAddress,
            JSON.stringify({ replacementsUsedMonth: usedThisMonth + 1 }),
          ],
        );
      }

      let deviceId: string;
      if (existingDev) {
        deviceId = existingDev.id;
        await client.query(
          `UPDATE public.devices
              SET device_label = $2,
                  hwid_signal_hash = $3,
                  os_version = $4,
                  status = 'ACTIVE',
                  deactivated_at = NULL,
                  last_ip = $5,
                  last_seen_at = NOW()
            WHERE id = $1`,
          [
            deviceId,
            input.deviceLabel,
            input.hwidSignalHash.toLowerCase(),
            input.osVersion,
            meta.ipAddress,
          ],
        );
      } else {
        deviceId = uuidv7();
        await client.query(
          `INSERT INTO public.devices (
             id, user_id, device_label, public_key_pem, public_key_fingerprint,
             hwid_signal_hash, os_version, status, last_ip, last_seen_at
           )
           VALUES ($1, $2, $3, $4, $5, $6, $7, 'ACTIVE', $8, NOW())`,
          [
            deviceId,
            userId,
            input.deviceLabel,
            normalizedPem,
            fingerprintSha256,
            input.hwidSignalHash.toLowerCase(),
            input.osVersion,
            meta.ipAddress,
          ],
        );
      }

      // Check if an ACTIVE activation already exists for (lic.id, deviceId)
      const activeActRes = await client.query<{ id: string }>(
        `SELECT id FROM public.license_activations
          WHERE license_id = $1 AND device_id = $2 AND user_id = $3 AND status = 'ACTIVE'
          LIMIT 1`,
        [lic.id, deviceId, userId],
      );

      let activationId: string;
      if (activeActRes.rows[0]) {
        activationId = activeActRes.rows[0].id;
        await client.query(
          `UPDATE public.license_activations SET last_revalidated_at = NOW() WHERE id = $1`,
          [activationId],
        );
      } else {
        activationId = uuidv7();
        await client.query('SAVEPOINT sp_license_activation');
        try {
          await client.query(
            `INSERT INTO public.license_activations (
               id, license_id, device_id, user_id, status, activated_at, last_revalidated_at
             )
             VALUES ($1, $2, $3, $4, 'ACTIVE', NOW(), NOW())`,
            [activationId, lic.id, deviceId, userId],
          );
          await client.query('RELEASE SAVEPOINT sp_license_activation');
        } catch (err: unknown) {
          await client.query('ROLLBACK TO SAVEPOINT sp_license_activation');
          const msg = err instanceof Error ? err.message : String(err);
          if (msg.includes('MAX_DEVICES_EXCEEDED')) {
            throw new AppError(
              409,
              'MAX_DEVICES_EXCEEDED',
              `Device limit (${lic.max_devices}) reached for your current plan. Deactivate or replace an existing device, or upgrade your plan.`,
              { maxDevices: lic.max_devices },
            );
          }
          if (msg.includes('LICENSE_NOT_ACTIVE')) {
            throw new AppError(403, 'LICENSE_EXPIRED_OR_INACTIVE', 'License is no longer active.');
          }
          throw err;
        }
      }

      // Upsert primary execution agent record for this device
      const agentRes = await client.query<{ id: string }>(
        `INSERT INTO public.agents (
           id, user_id, device_id, license_activation_id, agent_instance_key,
           agent_version, protocol_version, status, last_heartbeat_at
         )
         VALUES ($1, $2, $3, $4, 'primary', $5, 1, 'ONLINE', NOW())
         ON CONFLICT (device_id, agent_instance_key) DO UPDATE
           SET license_activation_id = EXCLUDED.license_activation_id,
               agent_version = EXCLUDED.agent_version,
               status = 'ONLINE',
               last_heartbeat_at = NOW()
         RETURNING id`,
        [uuidv7(), userId, deviceId, activationId, input.agentVersion],
      );
      const agentId = agentRes.rows[0]!.id;

      // Rotate any prior active device_sessions on this device and issue a fresh token family
      await client.query(
        `UPDATE public.device_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'REACTIVATED_NEW_SESSION'
          WHERE user_id = $1 AND device_id = $2 AND revoked_at IS NULL`,
        [userId, deviceId],
      );

      const deviceSessionId = uuidv7();
      const tokenFamilyId = uuidv7();
      const rawDeviceRefreshToken = generateOpaqueToken(36);
      const refreshHash = sha256Hex(rawDeviceRefreshToken);
      const refreshExpiresAt = new Date(Date.now() + DEVICE_REFRESH_TOKEN_TTL_MS);

      await client.query(
        `INSERT INTO public.device_sessions (
           id, device_id, user_id, token_family_id, refresh_token_hash, ip_address, expires_at
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7)`,
        [
          deviceSessionId,
          deviceId,
          userId,
          tokenFamilyId,
          refreshHash,
          meta.ipAddress,
          refreshExpiresAt,
        ],
      );

      await client.query(`UPDATE public.licenses SET last_validated_at = NOW() WHERE id = $1`, [
        lic.id,
      ]);

      await client.query(
        `INSERT INTO public.device_events (id, device_id, user_id, license_id, event_type, ip_address, metadata)
         VALUES ($1, $2, $3, $4, 'DEVICE_ACTIVATED', $5, $6::jsonb)`,
        [
          uuidv7(),
          deviceId,
          userId,
          lic.id,
          meta.ipAddress,
          JSON.stringify({
            activationId,
            agentId,
            agentVersion: input.agentVersion,
            replacedDeviceId: input.replaceDeviceId ?? null,
          }),
        ],
      );

      await client.query(
        `INSERT INTO public.license_events (id, license_id, user_id, event_type, from_status, to_status, metadata)
         VALUES ($1, $2, $3, 'DEVICE_ACTIVATED', $4, $4, $5::jsonb)`,
        [
          uuidv7(),
          lic.id,
          userId,
          lic.status,
          JSON.stringify({ deviceId, activationId }),
        ],
      );

      const leaseBundle = await issueSignedEntitlementLeaseInsideTx(
        client,
        userId,
        deviceId,
        globalSafety,
      );
      const accessJwt = signDeviceAccessJwt({
        userId,
        deviceId,
        deviceSessionId,
        licenseId: lic.id,
        entitlementVersion: leaseBundle.signedLease.payload.entitlementVersion,
      });

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'LICENSE_DEVICE_ACTIVATED',
        targetType: 'device',
        targetId: deviceId,
        afterState: {
          licenseId: lic.id,
          activationId,
          agentId,
          publicKeyFingerprint: fingerprintSha256,
          replacedDeviceId: input.replaceDeviceId ?? null,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        licenseId: lic.id,
        licenseCode: lic.license_code,
        activationId,
        deviceId,
        agentId,
        deviceAccessToken: accessJwt.token,
        deviceAccessTokenExpiresAt: accessJwt.expiresAt.toISOString(),
        deviceRefreshToken: rawDeviceRefreshToken,
        deviceRefreshTokenExpiresAt: refreshExpiresAt.toISOString(),
        signedEntitlementLease: leaseBundle.signedLease,
        serverEd25519PublicKey: getServerEd25519PublicKeyPem(),
      };
    });
  }

  public async validateDeviceLicense(userId: string, deviceId: string, _meta: RequestMeta) {
    const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

    return withTenantContext(this.pool, userId, async ({ client }) => {
      const leaseBundle = await issueSignedEntitlementLeaseInsideTx(
        client,
        userId,
        deviceId,
        globalSafety,
      );

      await client.query(
        `UPDATE public.licenses SET last_validated_at = NOW() WHERE id = $1 AND user_id = $2`,
        [leaseBundle.licenseId, userId],
      );
      await client.query(
        `UPDATE public.license_activations
            SET last_revalidated_at = NOW()
          WHERE license_id = $1 AND device_id = $2 AND user_id = $3 AND status = 'ACTIVE'`,
        [leaseBundle.licenseId, deviceId, userId],
      );

      return {
        valid: leaseBundle.canExecuteNewTrades,
        licenseId: leaseBundle.licenseId,
        licenseCode: leaseBundle.licenseCode,
        licenseStatus: leaseBundle.licenseStatus,
        signedEntitlementLease: leaseBundle.signedLease,
        serverTimeIso: new Date().toISOString(),
      };
    });
  }

  public async deactivateDevice(
    userId: string,
    deviceId: string,
    reason: string | undefined,
    meta: RequestMeta,
  ) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const devRes = await client.query<{ id: string; status: string }>(
        `SELECT id, status FROM public.devices WHERE id = $1 AND user_id = $2 FOR UPDATE`,
        [deviceId, userId],
      );
      if (devRes.rowCount === 0) {
        throw new AppError(404, 'DEVICE_NOT_FOUND', 'Device not found.');
      }

      const licRes = await client.query<{ id: string; status: string }>(
        `SELECT id, status FROM public.licenses WHERE user_id = $1 AND is_primary = TRUE`,
        [userId],
      );
      const licId = licRes.rows[0]?.id ?? null;

      await client.query(
        `UPDATE public.license_activations
            SET status = 'DEACTIVATED',
                deactivated_at = NOW(),
                termination_reason = $3
          WHERE device_id = $1 AND user_id = $2 AND status = 'ACTIVE'`,
        [deviceId, userId, reason ?? 'USER_DEACTIVATED'],
      );

      await client.query(
        `UPDATE public.devices
            SET status = CASE WHEN status = 'REVOKED' THEN 'REVOKED' ELSE 'DEACTIVATED' END,
                deactivated_at = COALESCE(deactivated_at, NOW())
          WHERE id = $1 AND user_id = $2`,
        [deviceId, userId],
      );

      await client.query(
        `UPDATE public.device_sessions
            SET revoked_at = NOW(),
                revoke_reason = 'DEVICE_DEACTIVATED'
          WHERE device_id = $1 AND user_id = $2 AND revoked_at IS NULL`,
        [deviceId, userId],
      );

      await client.query(
        `UPDATE public.agents SET status = 'OFFLINE' WHERE device_id = $1 AND user_id = $2`,
        [deviceId, userId],
      );

      await client.query(
        `UPDATE public.trading_configurations tc
            SET auto_trade_enabled = FALSE
           FROM public.mt5_accounts m
          WHERE tc.mt5_account_id = m.id
            AND m.user_id = $2
            AND m.device_id = $1`,
        [deviceId, userId],
      );

      await client.query(
        `UPDATE public.mt5_accounts
            SET connection_state = 'OFFLINE',
                device_id = NULL,
                agent_id = NULL
          WHERE device_id = $1 AND user_id = $2 AND status <> 'UNBOUND'`,
        [deviceId, userId],
      );

      const cancelledJobs = await client.query<{ id: string; old_status: string }>(
        `WITH target AS (
           SELECT id, status AS old_status
             FROM public.execution_jobs
            WHERE device_id = $1 AND user_id = $2
              AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
            FOR UPDATE
         )
         UPDATE public.execution_jobs j
            SET status = 'CANCELLED',
                safe_error_message = 'Device deactivated by customer'
           FROM target
          WHERE j.id = target.id
          RETURNING j.id, target.old_status`,
        [deviceId, userId],
      );
      for (const cj of cancelledJobs.rows) {
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, $4, 'CANCELLED', 'USER', 'Device deactivated')`,
          [uuidv7(), cj.id, userId, cj.old_status],
        );
      }

      await client.query(
        `INSERT INTO public.device_events (id, device_id, user_id, license_id, event_type, ip_address, metadata)
         VALUES ($1, $2, $3, $4, 'DEVICE_DEACTIVATED', $5, $6::jsonb)`,
        [
          uuidv7(),
          deviceId,
          userId,
          licId,
          meta.ipAddress,
          JSON.stringify({ reason: reason ?? 'USER_DEACTIVATED' }),
        ],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'LICENSE_DEVICE_DEACTIVATED',
        targetType: 'device',
        targetId: deviceId,
        reason: reason ?? 'Customer deactivated device',
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { deactivatedDeviceId: deviceId, status: 'DEACTIVATED' };
    });
  }

  public async adminRevokeLicense(params: {
    adminUserId: string;
    adminRole: PrivilegedActorRole;
    licenseId: string;
    reason: string;
    justification: string;
    meta: RequestMeta;
  }) {
    return withPrivilegedContext(
      this.pool,
      params.adminRole,
      params.adminUserId,
      async ({ client }) => {
        const licRes = await client.query<{ id: string; user_id: string; status: string }>(
          `SELECT id, user_id, status FROM public.licenses WHERE id = $1 FOR UPDATE`,
          [params.licenseId],
        );
        const lic = licRes.rows[0];
        if (!lic) {
          throw new AppError(404, 'LICENSE_NOT_FOUND', 'License not found.');
        }

        await client.query(
          `UPDATE public.licenses
              SET status = 'REVOKED',
                  revoked_at = COALESCE(revoked_at, NOW()),
                  revoked_reason = $2
            WHERE id = $1`,
          [lic.id, params.reason],
        );

        const acts = await client.query<{ device_id: string }>(
          `UPDATE public.license_activations
              SET status = 'REVOKED',
                  revoked_at = COALESCE(revoked_at, NOW()),
                  termination_reason = $2
            WHERE license_id = $1 AND status IN ('ACTIVE', 'DEACTIVATED')
            RETURNING device_id`,
          [lic.id, params.reason],
        );

        await client.query(
          `UPDATE public.devices
              SET status = 'REVOKED',
                  revoked_at = COALESCE(revoked_at, NOW())
            WHERE user_id = $1`,
          [lic.user_id],
        );

        await client.query(
          `UPDATE public.device_sessions
              SET revoked_at = NOW(),
                  revoke_reason = 'ADMIN_LICENSE_REVOKED'
            WHERE user_id = $1 AND revoked_at IS NULL`,
          [lic.user_id],
        );

        await client.query(
          `UPDATE public.agents SET status = 'REVOKED' WHERE user_id = $1`,
          [lic.user_id],
        );

        await client.query(
          `UPDATE public.trading_configurations
              SET auto_trade_enabled = FALSE
            WHERE user_id = $1`,
          [lic.user_id],
        );

        await client.query(
          `UPDATE public.mt5_accounts
              SET status = 'SUSPENDED',
                  connection_state = 'OFFLINE',
                  device_id = NULL,
                  agent_id = NULL
            WHERE user_id = $1 AND status <> 'UNBOUND'`,
          [lic.user_id],
        );

        const cancelledJobs = await client.query<{ id: string; old_status: string }>(
          `WITH target AS (
             SELECT id, status AS old_status
               FROM public.execution_jobs
              WHERE user_id = $1
                AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
              FOR UPDATE
           )
           UPDATE public.execution_jobs j
              SET status = 'CANCELLED',
                  safe_error_message = 'License revoked by administrator'
             FROM target
            WHERE j.id = target.id
            RETURNING j.id, target.old_status`,
          [lic.user_id],
        );
        for (const cj of cancelledJobs.rows) {
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, $4, 'CANCELLED', 'ADMIN', $5)`,
            [uuidv7(), cj.id, lic.user_id, cj.old_status, params.reason],
          );
        }

        await client.query(
          `INSERT INTO public.license_events (id, license_id, user_id, event_type, from_status, to_status, metadata)
           VALUES ($1, $2, $3, 'ADMIN_LICENSE_REVOKED', $4, 'REVOKED', $5::jsonb)`,
          [
            uuidv7(),
            lic.id,
            lic.user_id,
            lic.status,
            JSON.stringify({ reason: params.reason, revokedActivations: acts.rowCount ?? 0 }),
          ],
        );

        const auditRow = await appendAuditLog(client, {
          actorUserId: params.adminUserId,
          actorRole: params.adminRole,
          tenantUserId: lic.user_id,
          action: 'ADMIN_LICENSE_REVOKED',
          targetType: 'license',
          targetId: lic.id,
          reason: params.justification,
          beforeState: { status: lic.status },
          afterState: { status: 'REVOKED', revokedReason: params.reason },
          ipAddress: params.meta.ipAddress,
          userAgent: params.meta.userAgent,
          requestId: params.meta.requestId,
        });

        await client.query(
          `INSERT INTO public.admin_actions (
             id, audit_log_id, admin_user_id, admin_role, target_user_id,
             action_category, action_code, target_entity, target_entity_id, justification
           )
           VALUES ($1, $2, $3, $4, $5, 'LICENSE_GOVERNANCE', 'REVOKE_LICENSE', 'license', $6, $7)`,
          [
            uuidv7(),
            auditRow.id,
            params.adminUserId,
            params.adminRole,
            lic.user_id,
            lic.id,
            params.justification,
          ],
        );

        return {
          licenseId: lic.id,
          status: 'REVOKED',
          revokedActivationsCount: acts.rowCount ?? 0,
        };
      },
    );
  }
}
