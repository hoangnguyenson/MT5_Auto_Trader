import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withPrivilegedContext, withTenantContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import { getGlobalTradingSafetyPolicy } from '../admin/safety_policy.ts';
import { enforceWallClockSubscriptionExpiryInsideTx } from '../entitlements/entitlement.service.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import { assertZeroCredentialFields } from '../mt5/mt5.service.ts';

export const CANONICAL_JOB_TYPES = [
  'START_AUTO_TRADE',
  'STOP_AUTO_TRADE',
  'APPLY_CONFIG',
  'KILL_SWITCH_FLATTEN_BOT',
  'KILL_SWITCH_FLATTEN_ALL',
  'CLOSE_BOT_POSITION',
  'RECONCILE_ACCOUNT',
] as const;

export type CanonicalJobType = (typeof CANONICAL_JOB_TYPES)[number];

const PROTECTIVE_HALT_JOB_TYPES = new Set<CanonicalJobType>([
  'STOP_AUTO_TRADE',
  'KILL_SWITCH_FLATTEN_BOT',
  'KILL_SWITCH_FLATTEN_ALL',
  'CLOSE_BOT_POSITION',
  'RECONCILE_ACCOUNT',
]);

export interface SubmitTradingJobInput {
  mt5AccountId: string;
  jobType: CanonicalJobType;
  idempotencyKey: string;
  payload?: Record<string, unknown>;
  ttlSeconds?: number;
}

export interface TriggerKillSwitchInput {
  mt5AccountId?: string;
  action?: 'ACTIVATE' | 'UNLATCH';
  scope?: 'BOT_POSITIONS_ONLY' | 'ALL_ACCOUNT_POSITIONS';
  confirmFlattenAll?: boolean;
  reason?: string;
}

export class TradingJobService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  public async submitJob(userId: string, input: SubmitTradingJobInput, meta: RequestMeta) {
    assertZeroCredentialFields(input.payload);

    if (
      input.jobType === 'KILL_SWITCH_FLATTEN_ALL' &&
      input.payload?.confirmFlattenAll !== true
    ) {
      throw new AppError(
        400,
        'FLATTEN_ALL_CONFIRMATION_REQUIRED',
        'KILL_SWITCH_FLATTEN_ALL requires explicit confirmFlattenAll: true confirmation.',
      );
    }

    if (
      input.jobType === 'CLOSE_BOT_POSITION' &&
      (typeof input.payload?.mt5Ticket !== 'number' || !Number.isInteger(input.payload.mt5Ticket))
    ) {
      throw new AppError(
        400,
        'MT5_TICKET_REQUIRED',
        'CLOSE_BOT_POSITION requires an integer payload.mt5Ticket.',
      );
    }

      const globalSafety = await getGlobalTradingSafetyPolicy(this.pool);

      return withTenantContext(this.pool, userId, async ({ client }) => {
      await enforceWallClockSubscriptionExpiryInsideTx(client, userId);

      // Serialize concurrent job submissions with identical idempotencyKey
      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [userId]);

      const existing = await client.query<{
        id: string;
        mt5_account_id: string;
        job_type: CanonicalJobType;
        status: string;
        expires_at: Date;
        created_at: Date;
      }>(
        `SELECT id, mt5_account_id, job_type, status, expires_at, created_at
           FROM public.execution_jobs
          WHERE user_id = $1 AND idempotency_key = $2
          LIMIT 1`,
        [userId, input.idempotencyKey],
      );
      if (existing.rows[0]) {
        const ej = existing.rows[0];
        if (ej.mt5_account_id !== input.mt5AccountId || ej.job_type !== input.jobType) {
          throw new AppError(
            409,
            'IDEMPOTENCY_KEY_PAYLOAD_MISMATCH',
            'Idempotency key was already used with a different MT5 account or job type.',
          );
        }
        return {
          idempotentReplay: true,
          jobId: ej.id,
          mt5AccountId: ej.mt5_account_id,
          jobType: ej.job_type,
          status: ej.status,
          expiresAt: ej.expires_at.toISOString(),
        };
      }

      const accRes = await client.query<{
        id: string;
        status: string;
        agent_id: string | null;
        device_id: string | null;
        config_version: number | null;
        strategy_method: string | null;
        kill_switch_latched: boolean | null;
      }>(
        `SELECT m.id, m.status, m.agent_id, m.device_id,
                tc.config_version, tc.strategy_method, tc.kill_switch_latched
           FROM public.mt5_accounts m
           LEFT JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id
          WHERE m.id = $1 AND m.user_id = $2
          FOR UPDATE OF m`,
        [input.mt5AccountId, userId],
      );
      const acc = accRes.rows[0];
      if (!acc || acc.status === 'UNBOUND') {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'MT5 account not found.');
      }
      if (!acc.agent_id || !acc.device_id || acc.status === 'PENDING_AGENT_PROOF') {
        throw new AppError(
          422,
          'MT5_ACCOUNT_NOT_AGENT_VERIFIED',
          'Connect your local Windows MT5 Execution Agent to verify live MT5 ownership before dispatching jobs.',
        );
      }

      const isProtectiveHalt = PROTECTIVE_HALT_JOB_TYPES.has(input.jobType);
      if (!isProtectiveHalt) {
        if (!globalSafety.globalTradingEnabled) {
          throw new AppError(
            403,
            'GLOBAL_TRADING_HALTED',
            'Platform-wide automated trading is temporarily paused by system safety policy. Protective stop and kill-switch actions remain available.',
          );
        }
        if (acc.status !== 'ACTIVE') {
          throw new AppError(
            403,
            'MT5_ACCOUNT_NOT_ACTIVE',
            `MT5 account is in ${acc.status} status and cannot start new trading jobs.`,
          );
        }
        if (acc.kill_switch_latched) {
          throw new AppError(
            403,
            'KILL_SWITCH_LATCHED',
            'Emergency Kill-Switch is latched on this MT5 account. Unlatch Kill-Switch explicitly before starting automated trading.',
          );
        }

        const entRes = await client.query<{ can_execute_new_trades: boolean }>(
          `SELECT can_execute_new_trades
             FROM public.subscription_entitlement_snapshots
            WHERE user_id = $1 AND is_current = TRUE
            LIMIT 1`,
          [userId],
        );
        if (!entRes.rows[0]?.can_execute_new_trades) {
          throw new AppError(
            403,
            'ENTITLEMENT_DENIED',
            'Your subscription or license is not active for starting automated trading.',
          );
        }

        const inflightRes = await client.query<{ cnt: number }>(
          `SELECT COUNT(*)::int AS cnt
             FROM public.execution_jobs
            WHERE user_id = $1
              AND mt5_account_id = $2
              AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING', 'EXECUTING')`,
          [userId, acc.id],
        );
        const inflightCount = inflightRes.rows[0]?.cnt ?? 0;
        if (inflightCount >= globalSafety.maxConcurrentJobsPerAccount) {
          throw new AppError(
            429,
            'MAX_CONCURRENT_JOBS_EXCEEDED',
            `Maximum concurrent active execution jobs (${globalSafety.maxConcurrentJobsPerAccount}) reached for this MT5 account.`,
          );
        }
      }

      const jobId = uuidv7();
      const ttlSec = Math.min(Math.max(input.ttlSeconds ?? 300, 30), 3600);
      const expiresAt = new Date(Date.now() + ttlSec * 1000);

      await client.query(
        `INSERT INTO public.execution_jobs (
           id, user_id, agent_id, device_id, mt5_account_id,
           idempotency_key, job_type, strategy_id, config_version,
           payload, status, expires_at
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, 'CREATED', $11)`,
        [
          jobId,
          userId,
          acc.agent_id,
          acc.device_id,
          acc.id,
          input.idempotencyKey,
          input.jobType,
          acc.strategy_method ?? 'SYSTEM_CONTROL',
          acc.config_version ?? 1,
          JSON.stringify(input.payload ?? {}),
          expiresAt,
        ],
      );

      await client.query(
        `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
         VALUES ($1, $2, $3, NULL, 'CREATED', 'USER', 'Job created via Trading API')`,
        [uuidv7(), jobId, userId],
      );

      await client.query(`UPDATE public.execution_jobs SET status = 'QUEUED' WHERE id = $1`, [
        jobId,
      ]);
      await client.query(
        `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
         VALUES ($1, $2, $3, 'CREATED', 'QUEUED', 'SYSTEM', 'Pre-flight checks passed; queued for Agent poll')`,
        [uuidv7(), jobId, userId],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'TRADING_JOB_QUEUED',
        targetType: 'execution_job',
        targetId: jobId,
        afterState: {
          mt5AccountId: acc.id,
          jobType: input.jobType,
          status: 'QUEUED',
          expiresAt: expiresAt.toISOString(),
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        idempotentReplay: false,
        jobId,
        mt5AccountId: acc.id,
        jobType: input.jobType,
        status: 'QUEUED',
        expiresAt: expiresAt.toISOString(),
      };
    });
  }

  public async listMyJobs(userId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query(
        `SELECT id, agent_id, device_id, mt5_account_id, idempotency_key,
                job_type, strategy_id, config_version, payload, status,
                attempt_count, reconciliation_required, reconciled_at,
                result_summary, error_code, safe_error_message,
                created_at, queued_at, delivered_at, acknowledged_at,
                started_at, completed_at, expires_at
           FROM public.execution_jobs
          WHERE user_id = $1
          ORDER BY created_at DESC
          LIMIT 100`,
        [userId],
      );
      return { jobs: res.rows };
    });
  }

  public async getJobDetail(userId: string, jobId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const jobRes = await client.query(
        `SELECT id, agent_id, device_id, mt5_account_id, idempotency_key,
                job_type, strategy_id, config_version, payload, status,
                attempt_count, reconciliation_required, reconciled_at,
                result_summary, error_code, safe_error_message,
                created_at, queued_at, delivered_at, acknowledged_at,
                started_at, completed_at, expires_at
           FROM public.execution_jobs
          WHERE id = $1 AND user_id = $2`,
        [jobId, userId],
      );
      if (jobRes.rowCount === 0) {
        throw new AppError(404, 'EXECUTION_JOB_NOT_FOUND', 'Trading job not found.');
      }

      const eventsRes = await client.query(
        `SELECT id, from_status, to_status, actor_type, reason, metadata, created_at
           FROM public.execution_job_events
          WHERE job_id = $1 AND user_id = $2
          ORDER BY created_at ASC`,
        [jobId, userId],
      );

      return { job: jobRes.rows[0]!, events: eventsRes.rows };
    });
  }

  public async cancelJob(userId: string, jobId: string, meta: RequestMeta) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const res = await client.query<{ id: string; status: string }>(
        `SELECT id, status FROM public.execution_jobs WHERE id = $1 AND user_id = $2 FOR UPDATE`,
        [jobId, userId],
      );
      const job = res.rows[0];
      if (!job) {
        throw new AppError(404, 'EXECUTION_JOB_NOT_FOUND', 'Trading job not found.');
      }

      if (
        !['CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING'].includes(job.status)
      ) {
        throw new AppError(
          409,
          'CANNOT_CANCEL_INFLIGHT_OR_TERMINAL_JOB',
          `Cannot cancel job in ${job.status} status. Once EXECUTING, use Emergency Kill-Switch if immediate halt is required.`,
        );
      }

      await client.query(
        `UPDATE public.execution_jobs
            SET status = 'CANCELLED',
                safe_error_message = 'Cancelled by customer'
          WHERE id = $1`,
        [jobId],
      );

      await client.query(
        `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
         VALUES ($1, $2, $3, $4, 'CANCELLED', 'USER', 'Customer cancelled job')`,
        [uuidv7(), jobId, userId, job.status],
      );

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'TRADING_JOB_CANCELLED',
        targetType: 'execution_job',
        targetId: jobId,
        beforeState: { status: job.status },
        afterState: { status: 'CANCELLED' },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return { jobId, status: 'CANCELLED' };
    });
  }

  public async triggerOrUnlatchKillSwitch(
    userId: string,
    input: TriggerKillSwitchInput,
    meta: RequestMeta,
  ) {
    const action = input.action ?? 'ACTIVATE';
    const scope = input.scope ?? 'BOT_POSITIONS_ONLY';

    if (
      action === 'ACTIVATE' &&
      scope === 'ALL_ACCOUNT_POSITIONS' &&
      input.confirmFlattenAll !== true
    ) {
      throw new AppError(
        400,
        'FLATTEN_ALL_CONFIRMATION_REQUIRED',
        'Flattening ALL account positions (including manual trades) requires confirmFlattenAll: true.',
      );
    }

    return withTenantContext(this.pool, userId, async ({ client }) => {
      const targetAccounts = await client.query<{
        id: string;
        status: string;
        agent_id: string | null;
        device_id: string | null;
      }>(
        `SELECT id, status, agent_id, device_id
           FROM public.mt5_accounts
          WHERE user_id = $1
            AND status <> 'UNBOUND'
            AND ($2::uuid IS NULL OR id = $2)
          FOR UPDATE`,
        [userId, input.mt5AccountId ?? null],
      );

      if (targetAccounts.rowCount === 0) {
        throw new AppError(404, 'MT5_ACCOUNT_NOT_FOUND', 'No matching MT5 account found.');
      }

      if (action === 'UNLATCH') {
        for (const acc of targetAccounts.rows) {
          await client.query(
            `UPDATE public.trading_configurations
                SET kill_switch_latched = FALSE
              WHERE mt5_account_id = $1 AND user_id = $2`,
            [acc.id, userId],
          );
        }
        await appendAuditLog(client, {
          actorUserId: userId,
          actorRole: 'USER',
          tenantUserId: userId,
          action: 'TRADING_KILL_SWITCH_UNLATCHED',
          targetType: 'mt5_account',
          targetId: input.mt5AccountId ?? 'ALL_USER_ACCOUNTS',
          reason: input.reason ?? 'Customer unlatched Kill-Switch',
          ipAddress: meta.ipAddress,
          userAgent: meta.userAgent,
          requestId: meta.requestId,
        });
        return {
          action: 'UNLATCH',
          killSwitchLatched: false,
          affectedAccounts: targetAccounts.rows.map((a) => a.id),
          dispatchedJobIds: [],
        };
      }

      const dispatchedJobIds: string[] = [];
      const jobType: CanonicalJobType =
        scope === 'ALL_ACCOUNT_POSITIONS'
          ? 'KILL_SWITCH_FLATTEN_ALL'
          : 'KILL_SWITCH_FLATTEN_BOT';

      for (const acc of targetAccounts.rows) {
        await client.query(
          `UPDATE public.trading_configurations
              SET kill_switch_latched = TRUE,
                  kill_switch_scope = $3,
                  auto_trade_enabled = FALSE
            WHERE mt5_account_id = $1 AND user_id = $2`,
          [acc.id, userId, scope],
        );

        // Immediately cancel any pending/queued START_AUTO_TRADE or APPLY_CONFIG jobs
        const cancelled = await client.query<{ id: string; old_status: string }>(
          `WITH target AS (
             SELECT id, status AS old_status
               FROM public.execution_jobs
              WHERE mt5_account_id = $1 AND user_id = $2
                AND job_type IN ('START_AUTO_TRADE', 'APPLY_CONFIG')
                AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
              FOR UPDATE
           )
           UPDATE public.execution_jobs j
              SET status = 'CANCELLED',
                  safe_error_message = 'Cancelled by Emergency Kill-Switch'
             FROM target
            WHERE j.id = target.id
            RETURNING j.id, target.old_status`,
          [acc.id, userId],
        );
        for (const cj of cancelled.rows) {
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, $4, 'CANCELLED', 'USER', 'Emergency Kill-Switch activated')`,
            [uuidv7(), cj.id, userId, cj.old_status],
          );
        }

        if (acc.agent_id && acc.device_id) {
          const jobId = uuidv7();
          await client.query(
            `INSERT INTO public.execution_jobs (
               id, user_id, agent_id, device_id, mt5_account_id,
               idempotency_key, job_type, payload, status, queued_at, expires_at
             )
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, 'QUEUED', NOW(), NOW() + INTERVAL '15 minutes')`,
            [
              jobId,
              userId,
              acc.agent_id,
              acc.device_id,
              acc.id,
              `killswitch:${jobId}`,
              jobType,
              JSON.stringify({
                scope,
                confirmFlattenAll: scope === 'ALL_ACCOUNT_POSITIONS',
                reason: input.reason ?? 'Emergency Kill-Switch triggered by user',
              }),
            ],
          );
          await client.query(
            `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
             VALUES ($1, $2, $3, NULL, 'QUEUED', 'USER', 'Emergency Kill-Switch command queued')`,
            [uuidv7(), jobId, userId],
          );
          dispatchedJobIds.push(jobId);
        }
      }

      await appendAuditLog(client, {
        actorUserId: userId,
        actorRole: 'USER',
        tenantUserId: userId,
        action: 'TRADING_KILL_SWITCH_ACTIVATED',
        targetType: 'mt5_account',
        targetId: input.mt5AccountId ?? 'ALL_USER_ACCOUNTS',
        reason: input.reason ?? 'Emergency Kill-Switch triggered',
        afterState: {
          killSwitchLatched: true,
          scope,
          affectedAccounts: targetAccounts.rows.map((a) => a.id),
          dispatchedJobIds,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      return {
        action: 'ACTIVATE',
        killSwitchLatched: true,
        scope,
        affectedAccounts: targetAccounts.rows.map((a) => a.id),
        dispatchedJobIds,
      };
    });
  }

  public async getTradingHistory(userId: string) {
    return withTenantContext(this.pool, userId, async ({ client }) => {
      const events = await client.query(
        `SELECT id, agent_id, mt5_account_id, event_uuid, event_type, severity,
                client_order_id, mt5_ticket, mt5_retcode, summary, payload, occurred_at, created_at
           FROM public.agent_events
          WHERE user_id = $1
          ORDER BY occurred_at DESC
          LIMIT 150`,
        [userId],
      );
      return { events: events.rows };
    });
  }

  /**
   * Sweeps timed-out execution jobs:
   * - Pre-execution jobs past `expires_at` transition to `EXPIRED`.
   * - Unacknowledged `DELIVERED` jobs (> 30s, not yet expired) return to `QUEUED`.
   * - In-flight `EXECUTING` jobs (> 90s or past `expires_at`) transition STRICTLY to `UNKNOWN`
   *   (`reconciliation_required = TRUE`) — NEVER `FAILED` or `QUEUED`!
   */
  public async sweepTimedOutJobs(): Promise<{
    expiredPreExecCount: number;
    requeuedDeliveredCount: number;
    unknownInflightCount: number;
  }> {
    return withPrivilegedContext(this.pool, 'SYSTEM', null, async ({ client }) => {
      // 1. Pre-execution jobs past expires_at -> EXPIRED
      const expPre = await client.query<{ id: string; user_id: string; old_status: string }>(
        `WITH due AS (
           SELECT id, user_id, status AS old_status
             FROM public.execution_jobs
            WHERE status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
              AND expires_at <= NOW()
            FOR UPDATE SKIP LOCKED
         )
         UPDATE public.execution_jobs j
            SET status = 'EXPIRED',
                safe_error_message = 'Job expired before execution start'
           FROM due
          WHERE j.id = due.id
          RETURNING j.id, due.user_id, due.old_status`,
      );
      for (const row of expPre.rows) {
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, $4, 'EXPIRED', 'SYSTEM', 'TTL elapsed prior to Cloud CAS execution claim')`,
          [uuidv7(), row.id, row.user_id, row.old_status],
        );
      }

      // 2. Unacknowledged DELIVERED jobs > 30s (still unexpired) -> QUEUED
      const requeued = await client.query<{ id: string; user_id: string }>(
        `WITH stale_deliv AS (
           SELECT id, user_id
             FROM public.execution_jobs
            WHERE status = 'DELIVERED'
              AND delivered_at <= NOW() - INTERVAL '30 seconds'
              AND expires_at > NOW()
            FOR UPDATE SKIP LOCKED
         )
         UPDATE public.execution_jobs j
            SET status = 'QUEUED'
           FROM stale_deliv
          WHERE j.id = stale_deliv.id
          RETURNING j.id, stale_deliv.user_id`,
      );
      for (const row of requeued.rows) {
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, 'DELIVERED', 'QUEUED', 'SYSTEM', '30s delivery lease elapsed without ACK')`,
          [uuidv7(), row.id, row.user_id],
        );
      }

      // 3. Timed-out EXECUTING jobs -> UNKNOWN (reconciliation_required = TRUE)
      const unknownJobs = await client.query<{ id: string; user_id: string }>(
        `WITH timed_out AS (
           SELECT id, user_id
             FROM public.execution_jobs
            WHERE status = 'EXECUTING'
              AND (started_at <= NOW() - INTERVAL '90 seconds' OR expires_at <= NOW())
            FOR UPDATE SKIP LOCKED
         )
         UPDATE public.execution_jobs j
            SET status = 'UNKNOWN',
                reconciliation_required = TRUE,
                error_code = 'EXECUTION_TIMEOUT_RECONCILE_REQUIRED',
                safe_error_message = 'Execution timed out; awaiting 4-surface MT5 broker reconciliation'
           FROM timed_out
          WHERE j.id = timed_out.id
          RETURNING j.id, timed_out.user_id`,
      );
      for (const row of unknownJobs.rows) {
        await client.query(
          `INSERT INTO public.execution_job_events (id, job_id, user_id, from_status, to_status, actor_type, reason)
           VALUES ($1, $2, $3, 'EXECUTING', 'UNKNOWN', 'SYSTEM', 'Execution timeout; marked UNKNOWN pending MT5 reconciliation')`,
          [uuidv7(), row.id, row.user_id],
        );
      }

      return {
        expiredPreExecCount: expPre.rowCount ?? 0,
        requeuedDeliveredCount: requeued.rowCount ?? 0,
        unknownInflightCount: unknownJobs.rowCount ?? 0,
      };
    });
  }
}
