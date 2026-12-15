import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { type PrivilegedActorRole, withPrivilegedContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';

export interface GlobalTradingSafetyPolicy {
  globalTradingEnabled: boolean;
  maxLotCapCeiling: number;
  maxOpenPositionsCeiling: number;
  maxRiskPerTradePctCeiling: number;
  maxDailyLossPctCeiling: number;
  maxTotalDdPctCeiling: number;
  maxConcurrentJobsPerAccount: number;
  updatedAt: string | null;
  updatedByUserId: string | null;
}

export const DEFAULT_GLOBAL_TRADING_SAFETY_POLICY: GlobalTradingSafetyPolicy = {
  globalTradingEnabled: true,
  maxLotCapCeiling: 50.0,
  maxOpenPositionsCeiling: 20,
  maxRiskPerTradePctCeiling: 5.0,
  maxDailyLossPctCeiling: 20.0,
  maxTotalDdPctCeiling: 40.0,
  maxConcurrentJobsPerAccount: 5,
  updatedAt: null,
  updatedByUserId: null,
};

function coercePolicyFromState(
  state: Record<string, unknown> | null | undefined,
  updatedAt: Date | null,
  updatedByUserId: string | null,
): GlobalTradingSafetyPolicy {
  if (!state) {
    return { ...DEFAULT_GLOBAL_TRADING_SAFETY_POLICY };
  }
  return {
    globalTradingEnabled:
      typeof state.globalTradingEnabled === 'boolean'
        ? state.globalTradingEnabled
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.globalTradingEnabled,
    maxLotCapCeiling:
      typeof state.maxLotCapCeiling === 'number' && Number.isFinite(state.maxLotCapCeiling)
        ? state.maxLotCapCeiling
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.maxLotCapCeiling,
    maxOpenPositionsCeiling:
      typeof state.maxOpenPositionsCeiling === 'number' &&
      Number.isInteger(state.maxOpenPositionsCeiling)
        ? state.maxOpenPositionsCeiling
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.maxOpenPositionsCeiling,
    maxRiskPerTradePctCeiling:
      typeof state.maxRiskPerTradePctCeiling === 'number' &&
      Number.isFinite(state.maxRiskPerTradePctCeiling)
        ? state.maxRiskPerTradePctCeiling
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.maxRiskPerTradePctCeiling,
    maxDailyLossPctCeiling:
      typeof state.maxDailyLossPctCeiling === 'number' &&
      Number.isFinite(state.maxDailyLossPctCeiling)
        ? state.maxDailyLossPctCeiling
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.maxDailyLossPctCeiling,
    maxTotalDdPctCeiling:
      typeof state.maxTotalDdPctCeiling === 'number' &&
      Number.isFinite(state.maxTotalDdPctCeiling)
        ? state.maxTotalDdPctCeiling
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.maxTotalDdPctCeiling,
    maxConcurrentJobsPerAccount:
      typeof state.maxConcurrentJobsPerAccount === 'number' &&
      Number.isInteger(state.maxConcurrentJobsPerAccount)
        ? state.maxConcurrentJobsPerAccount
        : DEFAULT_GLOBAL_TRADING_SAFETY_POLICY.maxConcurrentJobsPerAccount,
    updatedAt: updatedAt ? updatedAt.toISOString() : null,
    updatedByUserId: updatedByUserId ?? null,
  };
}

/**
 * Reads the active platform-wide Global Trading Safety Policy from the tamper-evident
 * PostgreSQL `audit_logs` ledger (`target_type = 'global_trading_safety'`), falling back
 * to conservative production defaults if no administrative override has been saved yet.
 */
export async function getGlobalTradingSafetyPolicy(
  pool: pg.Pool,
): Promise<GlobalTradingSafetyPolicy> {
  return withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
    const res = await client.query<{
      actor_user_id: string | null;
      after_state: Record<string, unknown> | null;
      created_at: Date;
    }>(
      `SELECT actor_user_id, after_state, created_at
         FROM public.audit_logs
        WHERE target_type = 'global_trading_safety'
          AND target_id = 'GLOBAL_TRADING_SAFETY_POLICY'
        ORDER BY seq_no DESC
        LIMIT 1`,
    );
    const latest = res.rows[0];
    if (!latest) {
      return { ...DEFAULT_GLOBAL_TRADING_SAFETY_POLICY };
    }
    return coercePolicyFromState(latest.after_state, latest.created_at, latest.actor_user_id);
  });
}

export interface UpdateGlobalSafetyInput {
  globalTradingEnabled?: boolean;
  maxLotCapCeiling?: number;
  maxOpenPositionsCeiling?: number;
  maxRiskPerTradePctCeiling?: number;
  maxDailyLossPctCeiling?: number;
  maxTotalDdPctCeiling?: number;
  maxConcurrentJobsPerAccount?: number;
  justification: string;
  ticketReference?: string;
}

export async function updateGlobalTradingSafetyPolicy(
  pool: pg.Pool,
  params: {
    adminUserId: string;
    adminRole: PrivilegedActorRole;
    input: UpdateGlobalSafetyInput;
    ipAddress: string;
    userAgent: string;
    requestId: string;
  },
): Promise<GlobalTradingSafetyPolicy> {
  return withPrivilegedContext(
    pool,
    params.adminRole,
    params.adminUserId,
    async ({ client }) => {
      // Serialize concurrent administrative safety policy mutations (HIGH-T11-02)
      await client.query('SELECT pg_catalog.pg_advisory_xact_lock(2026121501)');

      const currentRes = await client.query<{
        actor_user_id: string | null;
        after_state: Record<string, unknown> | null;
        created_at: Date;
      }>(
        `SELECT actor_user_id, after_state, created_at
           FROM public.audit_logs
          WHERE target_type = 'global_trading_safety'
            AND target_id = 'GLOBAL_TRADING_SAFETY_POLICY'
          ORDER BY seq_no DESC
          LIMIT 1`,
      );
      const prevRow = currentRes.rows[0];
      const beforePolicy = coercePolicyFromState(
        prevRow?.after_state,
        prevRow?.created_at ?? null,
        prevRow?.actor_user_id ?? null,
      );

      const nextDailyDd =
        params.input.maxDailyLossPctCeiling ?? beforePolicy.maxDailyLossPctCeiling;
      const nextTotalDd =
        params.input.maxTotalDdPctCeiling ?? beforePolicy.maxTotalDdPctCeiling;
      if (nextDailyDd > nextTotalDd) {
        throw new AppError(
          400,
          'INVALID_GLOBAL_SAFETY_DD_CEILING',
          'maxDailyLossPctCeiling cannot exceed maxTotalDdPctCeiling.',
        );
      }

      const nextState = {
        globalTradingEnabled:
          params.input.globalTradingEnabled ?? beforePolicy.globalTradingEnabled,
        maxLotCapCeiling: params.input.maxLotCapCeiling ?? beforePolicy.maxLotCapCeiling,
        maxOpenPositionsCeiling:
          params.input.maxOpenPositionsCeiling ?? beforePolicy.maxOpenPositionsCeiling,
        maxRiskPerTradePctCeiling:
          params.input.maxRiskPerTradePctCeiling ?? beforePolicy.maxRiskPerTradePctCeiling,
        maxDailyLossPctCeiling: nextDailyDd,
        maxTotalDdPctCeiling: nextTotalDd,
        maxConcurrentJobsPerAccount:
          params.input.maxConcurrentJobsPerAccount ?? beforePolicy.maxConcurrentJobsPerAccount,
      };

      const auditRow = await appendAuditLog(client, {
        actorUserId: params.adminUserId,
        actorRole: params.adminRole,
        tenantUserId: null,
        action: 'ADMIN_GLOBAL_TRADING_SAFETY_UPDATED',
        targetType: 'global_trading_safety',
        targetId: 'GLOBAL_TRADING_SAFETY_POLICY',
        reason: params.input.justification,
        beforeState: {
          globalTradingEnabled: beforePolicy.globalTradingEnabled,
          maxLotCapCeiling: beforePolicy.maxLotCapCeiling,
          maxOpenPositionsCeiling: beforePolicy.maxOpenPositionsCeiling,
          maxRiskPerTradePctCeiling: beforePolicy.maxRiskPerTradePctCeiling,
          maxDailyLossPctCeiling: beforePolicy.maxDailyLossPctCeiling,
          maxTotalDdPctCeiling: beforePolicy.maxTotalDdPctCeiling,
          maxConcurrentJobsPerAccount: beforePolicy.maxConcurrentJobsPerAccount,
        },
        afterState: nextState,
        ipAddress: params.ipAddress,
        userAgent: params.userAgent,
        requestId: params.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role,
           action_category, action_code, target_entity, target_entity_id,
           justification, ticket_reference
         )
         VALUES ($1, $2, $3, $4, 'TRADING_SAFETY', 'UPDATE_GLOBAL_SAFETY_LIMITS', 'global_trading_safety', 'GLOBAL_TRADING_SAFETY_POLICY', $5, $6)`,
        [
          uuidv7(),
          auditRow.id,
          params.adminUserId,
          params.adminRole,
          params.input.justification,
          params.input.ticketReference ?? null,
        ],
      );

      return coercePolicyFromState(nextState, auditRow.created_at, params.adminUserId);
    },
  );
}
