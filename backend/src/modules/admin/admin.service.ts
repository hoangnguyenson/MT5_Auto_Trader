import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { appendAuditLog, verifyAuditHashChain } from '../../db/audit.ts';
import { type PrivilegedActorRole, withPrivilegedContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import type { BillingService } from '../billing/billing.service.ts';
import { recompileEntitlementsAndLicenseInsideTx } from '../entitlements/entitlement.service.ts';
import type { RequestMeta } from '../licensing/licensing.service.ts';
import {
  getGlobalTradingSafetyPolicy,
  type UpdateGlobalSafetyInput,
  updateGlobalTradingSafetyPolicy,
} from './safety_policy.ts';

function escapeSqlLikeWildcards(input: string): string {
  return input.replace(/[\\%_]/g, (ch) => `\\${ch}`);
}

export interface AdminGrantSubscriptionInput {
  targetUserId: string;
  planCode: 'FREE' | 'BASIC' | 'PRO';
  durationDays: number;
  currency?: 'VND' | 'USD';
  justification: string;
  ticketReference?: string;
}

export interface AdminAdjustSubscriptionInput {
  action:
    | 'CHANGE_PLAN'
    | 'EXTEND_EXPIRY'
    | 'CANCEL_SUBSCRIPTION'
    | 'EXPIRE_NOW'
    | 'SUSPEND_SUBSCRIPTION'
    | 'REACTIVATE_SUBSCRIPTION';
  planCode?: 'FREE' | 'BASIC' | 'PRO';
  extendDays?: number;
  justification: string;
  ticketReference?: string;
}

export interface AdminPublishReleaseInput {
  version: string;
  minProtocolVersion?: number;
  downloadUrl: string;
  sha256Checksum: string;
  sizeBytes: number;
  ed25519Signature: string;
  releaseNotes: string;
  isMandatory?: boolean;
  justification: string;
  ticketReference?: string;
}

export class AdminService {
  private readonly pool: pg.Pool;
  private readonly billing: BillingService;

  constructor(pool: pg.Pool, billing: BillingService) {
    this.pool = pool;
    this.billing = billing;
  }

  /**
   * Phase 8 Executive Dashboard Summary.
   * Monetary values (MRR & 30-day revenue) are strictly separated by currency (`VND` vs `USD`)
   * in exact integer minor units — never mixed via unverified exchange rates (Rule 6 / Section 6.2).
   */
  public async getDashboardSummary(adminUserId: string, adminRole: PrivilegedActorRole) {
    const [safetyPolicy, auditHealth] = await Promise.all([
      getGlobalTradingSafetyPolicy(this.pool),
      verifyAuditHashChain(this.pool),
    ]);

    const metrics = await withPrivilegedContext(
      this.pool,
      adminRole,
      adminUserId,
      async ({ client }) => {
        const usersRes = await client.query<{
          total: number;
          active: number;
          suspended: number;
          pending_verification: number;
        }>(
          `SELECT COUNT(*)::int AS total,
                  COUNT(*) FILTER (WHERE status = 'ACTIVE')::int AS active,
                  COUNT(*) FILTER (WHERE status = 'SUSPENDED')::int AS suspended,
                  COUNT(*) FILTER (WHERE status = 'PENDING_VERIFICATION')::int AS pending_verification
             FROM public.users`,
        );

        const subsRes = await client.query<{
          active: number;
          past_due: number;
          expired: number;
          cancelled: number;
          suspended: number;
        }>(
          `SELECT COUNT(*) FILTER (WHERE status = 'ACTIVE' AND current_period_end > NOW())::int AS active,
                  COUNT(*) FILTER (WHERE status = 'PAST_DUE')::int AS past_due,
                  COUNT(*) FILTER (WHERE status = 'EXPIRED' OR (status = 'ACTIVE' AND current_period_end <= NOW()))::int AS expired,
                  COUNT(*) FILTER (WHERE status = 'CANCELLED')::int AS cancelled,
                  COUNT(*) FILTER (WHERE status = 'SUSPENDED')::int AS suspended
             FROM public.subscriptions`,
        );

        // Monthly Recurring Revenue normalized per currency in integer minor units (no cross-currency FX guessing)
        const mrrRes = await client.query<{
          currency: string;
          mrr_minor: string;
        }>(
          `SELECT s.currency,
                  COALESCE(
                    SUM(
                      ROUND(
                        COALESCE(pp.amount_minor, 0)::numeric /
                        GREATEST(COALESCE(NULLIF(pp.interval_months, 0), 1), 1)
                      )
                    )::bigint,
                    0
                  )::text AS mrr_minor
             FROM public.subscriptions s
             LEFT JOIN public.plan_prices pp ON pp.id = s.plan_price_id
            WHERE s.status IN ('ACTIVE', 'PAST_DUE')
              AND s.current_period_end > NOW()
              AND s.billing_model IN ('RECURRING', 'FIXED_DURATION')
            GROUP BY s.currency`,
        );

        const rev30dRes = await client.query<{
          currency: string;
          rev_minor: string;
        }>(
          `SELECT pt.currency,
                  GREATEST(
                    0,
                    COALESCE(SUM(pt.amount_minor), 0) -
                    COALESCE(
                      SUM(
                        (SELECT COALESCE(SUM(pr.amount_minor), 0)
                           FROM public.payment_refunds pr
                          WHERE pr.payment_transaction_id = pt.id
                            AND pr.status = 'SUCCEEDED')
                      ),
                      0
                    )
                  )::text AS rev_minor
             FROM public.payment_transactions pt
            WHERE pt.status IN ('SUCCEEDED', 'REFUNDED')
              AND COALESCE(pt.paid_at, pt.created_at) >= NOW() - INTERVAL '30 days'
            GROUP BY pt.currency`,
        );

        const paymentsRes = await client.query<{
          succeeded: number;
          failed: number;
          pending: number;
          refunded: number;
        }>(
          `SELECT COUNT(*) FILTER (WHERE pt.status = 'SUCCEEDED')::int AS succeeded,
                  COUNT(*) FILTER (WHERE pt.status = 'FAILED')::int AS failed,
                  COUNT(*) FILTER (WHERE pt.status IN ('PENDING', 'PROCESSING'))::int AS pending,
                  COUNT(*) FILTER (
                    WHERE pt.status = 'REFUNDED'
                       OR EXISTS (
                         SELECT 1 FROM public.payment_refunds pr
                          WHERE pr.payment_transaction_id = pt.id AND pr.status = 'SUCCEEDED'
                       )
                  )::int AS refunded
             FROM public.payment_transactions pt`,
        );

        const webhooksRes = await client.query<{
          quarantined: number;
          failed: number;
        }>(
          `SELECT COUNT(*) FILTER (WHERE processing_status = 'QUARANTINED_MISMATCH')::int AS quarantined,
                  COUNT(*) FILTER (WHERE processing_status = 'FAILED')::int AS failed
             FROM public.payment_webhook_events`,
        );

        const mt5Res = await client.query<{
          total_bound: number;
          active_connected: number;
          kill_switch_latched: number;
        }>(
          `SELECT COUNT(*) FILTER (WHERE m.status <> 'UNBOUND')::int AS total_bound,
                  COUNT(*) FILTER (WHERE m.status = 'ACTIVE' AND m.connection_state = 'ONLINE')::int AS active_connected,
                  COUNT(*) FILTER (WHERE COALESCE(tc.kill_switch_latched, FALSE) = TRUE AND m.status <> 'UNBOUND')::int AS kill_switch_latched
             FROM public.mt5_accounts m
             LEFT JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id`,
        );

        const agentsRes = await client.query<{
          total_agents: number;
          online_agents: number;
        }>(
          `SELECT COUNT(*)::int AS total_agents,
                  COUNT(*) FILTER (
                    WHERE status = 'ONLINE'
                      AND last_heartbeat_at IS NOT NULL
                      AND last_heartbeat_at >= NOW() - INTERVAL '120 seconds'
                  )::int AS online_agents
             FROM public.agents`,
        );

        const jobsRes = await client.query<{
          inflight: number;
          succeeded_24h: number;
          failed_24h: number;
          unknown_reconciliation_required: number;
        }>(
          `SELECT COUNT(*) FILTER (
                    WHERE status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING', 'EXECUTING')
                  )::int AS inflight,
                  COUNT(*) FILTER (WHERE status = 'SUCCEEDED' AND completed_at >= NOW() - INTERVAL '24 hours')::int AS succeeded_24h,
                  COUNT(*) FILTER (WHERE status = 'FAILED' AND completed_at >= NOW() - INTERVAL '24 hours')::int AS failed_24h,
                  COUNT(*) FILTER (WHERE status = 'UNKNOWN' OR reconciliation_required = TRUE)::int AS unknown_reconciliation_required
             FROM public.execution_jobs`,
        );

        const mrrByCurrency: Record<'VND' | 'USD', number> = { VND: 0, USD: 0 };
        for (const row of mrrRes.rows) {
          const cur = row.currency.trim() as 'VND' | 'USD';
          if (cur === 'VND' || cur === 'USD') {
            mrrByCurrency[cur] = Number(row.mrr_minor);
          }
        }

        const revenue30dByCurrency: Record<'VND' | 'USD', number> = { VND: 0, USD: 0 };
        for (const row of rev30dRes.rows) {
          const cur = row.currency.trim() as 'VND' | 'USD';
          if (cur === 'VND' || cur === 'USD') {
            revenue30dByCurrency[cur] = Number(row.rev_minor);
          }
        }

        return {
          users: {
            total: usersRes.rows[0]?.total ?? 0,
            active: usersRes.rows[0]?.active ?? 0,
            suspended: usersRes.rows[0]?.suspended ?? 0,
            pendingVerification: usersRes.rows[0]?.pending_verification ?? 0,
          },
          subscriptions: {
            active: subsRes.rows[0]?.active ?? 0,
            pastDue: subsRes.rows[0]?.past_due ?? 0,
            expired: subsRes.rows[0]?.expired ?? 0,
            cancelled: subsRes.rows[0]?.cancelled ?? 0,
            suspended: subsRes.rows[0]?.suspended ?? 0,
          },
          mrrMinorByCurrency: mrrByCurrency,
          revenue30dMinorByCurrency: revenue30dByCurrency,
          payments: {
            succeeded: paymentsRes.rows[0]?.succeeded ?? 0,
            failed: paymentsRes.rows[0]?.failed ?? 0,
            pending: paymentsRes.rows[0]?.pending ?? 0,
            refunded: paymentsRes.rows[0]?.refunded ?? 0,
            quarantinedWebhooks: webhooksRes.rows[0]?.quarantined ?? 0,
            failedWebhooks: webhooksRes.rows[0]?.failed ?? 0,
          },
          mt5: {
            totalBoundAccounts: mt5Res.rows[0]?.total_bound ?? 0,
            activeConnectedAccounts: mt5Res.rows[0]?.active_connected ?? 0,
            killSwitchLatchedAccounts: mt5Res.rows[0]?.kill_switch_latched ?? 0,
            totalAgents: agentsRes.rows[0]?.total_agents ?? 0,
            onlineAgents: agentsRes.rows[0]?.online_agents ?? 0,
          },
          tradingJobs: {
            queuedOrExecuting: jobsRes.rows[0]?.inflight ?? 0,
            succeeded24h: jobsRes.rows[0]?.succeeded_24h ?? 0,
            failed24h: jobsRes.rows[0]?.failed_24h ?? 0,
            unknownReconciliationRequired: jobsRes.rows[0]?.unknown_reconciliation_required ?? 0,
          },
        };
      },
    );

    return {
      ...metrics,
      systemHealth: {
        dbConnected: true,
        auditChainValid: auditHealth.valid,
        auditTotalEntries: auditHealth.totalEntries,
        globalTradingEnabled: safetyPolicy.globalTradingEnabled,
        serverTime: new Date().toISOString(),
      },
      globalSafetyPolicy: safetyPolicy,
    };
  }

  public async getUserInspectionDetail(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    targetUserId: string,
  ) {
    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const userRes = await client.query(
        `SELECT u.id, u.email, u.status, u.totp_enabled, u.email_verified_at,
                u.failed_login_count, u.locked_until, u.entitlement_version,
                u.last_login_at, u.created_at,
                p.full_name, p.country_code, p.preferred_currency, p.referral_code,
                p.affiliate_extension_seconds_available,
                COALESCE(array_agg(r.code ORDER BY r.code) FILTER (WHERE r.code IS NOT NULL), ARRAY['USER']::varchar[]) AS roles
           FROM public.users u
           LEFT JOIN public.user_profiles p ON p.user_id = u.id
           LEFT JOIN public.user_roles ur ON ur.user_id = u.id
           LEFT JOIN public.roles r ON r.id = ur.role_id
          WHERE u.id = $1
          GROUP BY u.id, p.full_name, p.country_code, p.preferred_currency, p.referral_code, p.affiliate_extension_seconds_available`,
        [targetUserId],
      );
      const user = userRes.rows[0];
      if (!user) {
        throw new AppError(404, 'USER_NOT_FOUND', 'Target user not found.');
      }

      const subsRes = await client.query(
        `SELECT s.id, p.code AS plan_code, p.name AS plan_name, s.billing_model,
                s.status, s.currency, s.auto_renew_authorized, s.cancel_at_period_end,
                s.current_period_start, s.current_period_end, s.grace_period_ends_at,
                s.created_at, s.updated_at
           FROM public.subscriptions s
           JOIN public.plans p ON p.id = s.plan_id
          WHERE s.user_id = $1
          ORDER BY s.created_at DESC
          LIMIT 20`,
        [targetUserId],
      );
      const entRes = await client.query(
        `SELECT entitlement_version, effective_status, can_execute_new_trades,
                allow_demo_mt5, allow_real_mt5, max_demo_mt5_accounts, max_real_mt5_accounts,
                max_activated_devices, max_lot_size, allowed_strategies, allowed_categories,
                allow_ai_18d, allow_prop_firm_shield, valid_from, valid_until
           FROM public.subscription_entitlement_snapshots
          WHERE user_id = $1 AND is_current = TRUE
          LIMIT 1`,
        [targetUserId],
      );
      const licRes = await client.query(
        `SELECT id, license_code, is_primary, status, max_devices, expires_at, revoked_at, revoked_reason
           FROM public.licenses
          WHERE user_id = $1
          ORDER BY is_primary DESC, created_at DESC`,
        [targetUserId],
      );
      const devicesRes = await client.query(
        `SELECT id, device_label, public_key_fingerprint, os_version, status, last_ip, last_seen_at, created_at
           FROM public.devices
          WHERE user_id = $1
          ORDER BY created_at DESC`,
        [targetUserId],
      );
      const mt5Res = await client.query(
        `SELECT m.id, m.mt5_login, m.broker_name, m.broker_server, m.account_mode,
                m.status, m.connection_state, m.latest_balance, m.latest_equity,
                m.floating_pnl, m.open_bot_positions, m.last_synced_at,
                tc.auto_trade_enabled, tc.strategy_method, tc.kill_switch_latched
           FROM public.mt5_accounts m
           LEFT JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id
          WHERE m.user_id = $1
          ORDER BY m.created_at DESC`,
        [targetUserId],
      );
      const txRes = await client.query(
        `SELECT id, provider_code, provider_transaction_id, currency, amount_minor, status, paid_at, created_at
           FROM public.payment_transactions
          WHERE user_id = $1
          ORDER BY created_at DESC
          LIMIT 20`,
        [targetUserId],
      );
      const auditRes = await client.query(
        `SELECT id, seq_no, actor_user_id, actor_role, action, target_type, target_id, reason, ip_address, created_at
           FROM public.audit_logs
          WHERE tenant_user_id = $1
          ORDER BY seq_no DESC
          LIMIT 30`,
        [targetUserId],
      );

      return {
        user: {
          ...user,
          affiliate_extension_seconds_available: Number(
            user.affiliate_extension_seconds_available ?? 0,
          ),
        },
        subscriptions: subsRes.rows,
        currentEntitlements: entRes.rows[0] ?? null,
        licenses: licRes.rows,
        devices: devicesRes.rows,
        mt5Accounts: mt5Res.rows,
        recentPayments: txRes.rows.map((tx) => ({
          ...tx,
          amount_minor: Number(tx.amount_minor),
        })),
        recentActivity: auditRes.rows.map((a) => ({
          ...a,
          seq_no: Number(a.seq_no),
        })),
      };
    });
  }

  public async listSubscriptions(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    filters: { status?: string; q?: string; limit?: number },
  ) {
    const escapedSearch = escapeSqlLikeWildcards((filters.q ?? '').trim().toLowerCase());
    const statusFilter = filters.status?.trim().toUpperCase() || null;
    const limit = Math.min(100, Math.max(1, filters.limit ?? 50));

    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const res = await client.query(
        `SELECT s.id, s.user_id, u.email AS user_email, up.full_name AS user_full_name,
                p.code AS plan_code, p.name AS plan_name,
                s.billing_model, s.status, s.currency, s.auto_renew_authorized,
                s.cancel_at_period_end, s.current_period_start, s.current_period_end,
                s.grace_period_ends_at, pv.code AS provider_code,
                s.created_at, s.updated_at
           FROM public.subscriptions s
           JOIN public.users u ON u.id = s.user_id
           LEFT JOIN public.user_profiles up ON up.user_id = u.id
           JOIN public.plans p ON p.id = s.plan_id
           LEFT JOIN public.payment_providers pv ON pv.id = s.payment_provider_id
          WHERE ($1::varchar IS NULL OR s.status = $1)
            AND (
              $2 = ''
              OR u.email LIKE '%' || $2 || '%' ESCAPE '\'
              OR lower(p.code) LIKE '%' || $2 || '%' ESCAPE '\'
            )
          ORDER BY
            CASE WHEN s.status = 'PAST_DUE' THEN 0 WHEN s.status = 'ACTIVE' THEN 1 ELSE 2 END ASC,
            s.updated_at DESC
          LIMIT $3`,
        [statusFilter, escapedSearch, limit],
      );
      return { subscriptions: res.rows };
    });
  }

  /**
   * Audited administrative subscription grant (e.g., manual support compensation, enterprise invoice,
   * or trial reset). Supersedes any live subscription safely and recompiles entitlements & license.
   */
  public async grantSubscription(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    input: AdminGrantSubscriptionInput,
    meta: RequestMeta,
  ) {
    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const userRes = await client.query<{ id: string; email: string }>(
        `SELECT id, email FROM public.users WHERE id = $1 FOR UPDATE`,
        [input.targetUserId],
      );
      if (!userRes.rows[0]) {
        throw new AppError(404, 'USER_NOT_FOUND', 'Target user not found.');
      }

      const planRes = await client.query<{ id: string; code: string }>(
        `SELECT id, code FROM public.plans WHERE code = $1 AND status = 'ACTIVE'`,
        [input.planCode],
      );
      const plan = planRes.rows[0];
      if (!plan) {
        throw new AppError(404, 'PLAN_NOT_FOUND', 'Target subscription plan not found.');
      }

      const liveRes = await client.query<{
        id: string;
        status: string;
        current_period_end: Date;
      }>(
        `SELECT id, status, current_period_end
           FROM public.subscriptions
          WHERE user_id = $1 AND status IN ('ACTIVE', 'PAST_DUE')
          FOR UPDATE`,
        [input.targetUserId],
      );
      const oldLive = liveRes.rows[0] ?? null;

      if (oldLive) {
        await client.query(
          `UPDATE public.subscriptions
              SET status = 'SUPERSEDED',
                  auto_renew_authorized = FALSE
            WHERE id = $1`,
          [oldLive.id],
        );
      }

      const newSubId = uuidv7();
      const now = new Date();
      const periodEnd = new Date(now.getTime() + input.durationDays * 86_400_000);
      const billingModel = input.planCode === 'FREE' ? 'TRIAL' : 'FIXED_DURATION';
      const currency = input.currency ?? 'USD';

      await client.query(
        `INSERT INTO public.subscriptions (
           id, user_id, plan_id, billing_model, status, currency,
           auto_renew_authorized, current_period_start, current_period_end
         )
         VALUES ($1, $2, $3, $4, 'ACTIVE', $5, FALSE, $6, $7)`,
        [newSubId, input.targetUserId, plan.id, billingModel, currency, now, periodEnd],
      );

      if (oldLive) {
        await client.query(
          `UPDATE public.subscriptions SET superseded_by_subscription_id = $2 WHERE id = $1`,
          [oldLive.id, newSubId],
        );
        await client.query(
          `INSERT INTO public.subscription_events (
             id, subscription_id, user_id, event_type, from_status, to_status,
             period_end_before, period_end_after, metadata
           )
           VALUES ($1, $2, $3, 'ADMIN_SUPERSEDED', $4, 'SUPERSEDED', $5, $5, $6::jsonb)`,
          [
            uuidv7(),
            oldLive.id,
            input.targetUserId,
            oldLive.status,
            oldLive.current_period_end,
            JSON.stringify({ supersededBySubscriptionId: newSubId, adminUserId }),
          ],
        );
      }

      await client.query(
        `INSERT INTO public.subscription_events (
           id, subscription_id, user_id, event_type, from_status, to_status,
           period_end_before, period_end_after, metadata
         )
         VALUES ($1, $2, $3, 'ADMIN_GRANTED', NULL, 'ACTIVE', NULL, $4, $5::jsonb)`,
        [
          uuidv7(),
          newSubId,
          input.targetUserId,
          periodEnd,
          JSON.stringify({
            planCode: input.planCode,
            durationDays: input.durationDays,
            justification: input.justification,
          }),
        ],
      );

      const entitlements = await recompileEntitlementsAndLicenseInsideTx(
        client,
        input.targetUserId,
        'ADMIN_SUBSCRIPTION_GRANTED',
      );

      const auditRow = await appendAuditLog(client, {
        actorUserId: adminUserId,
        actorRole: adminRole,
        tenantUserId: input.targetUserId,
        action: 'ADMIN_SUBSCRIPTION_GRANTED',
        targetType: 'subscription',
        targetId: newSubId,
        reason: input.justification,
        beforeState: oldLive ? { oldSubscriptionId: oldLive.id, oldStatus: oldLive.status } : null,
        afterState: {
          subscriptionId: newSubId,
          planCode: input.planCode,
          durationDays: input.durationDays,
          periodEnd: periodEnd.toISOString(),
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role, target_user_id,
           action_category, action_code, target_entity, target_entity_id,
           justification, ticket_reference
         )
         VALUES ($1, $2, $3, $4, $5, 'SUBSCRIPTION_GOVERNANCE', 'GRANT_SUBSCRIPTION', 'subscription', $6, $7, $8)`,
        [
          uuidv7(),
          auditRow.id,
          adminUserId,
          adminRole,
          input.targetUserId,
          newSubId,
          input.justification,
          input.ticketReference ?? null,
        ],
      );

      return {
        subscriptionId: newSubId,
        planCode: input.planCode,
        status: 'ACTIVE',
        currentPeriodEnd: periodEnd.toISOString(),
        entitlementVersion: entitlements.entitlementVersion,
      };
    });
  }

  public async adjustSubscription(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    subscriptionId: string,
    input: AdminAdjustSubscriptionInput,
    meta: RequestMeta,
  ) {
    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const subRes = await client.query<{
        id: string;
        user_id: string;
        plan_id: string;
        plan_price_id: string | null;
        plan_code: string;
        billing_model: string;
        currency: string;
        status: string;
        current_period_start: Date;
        current_period_end: Date;
        interval_months: number | null;
      }>(
        `SELECT s.id, s.user_id, s.plan_id, s.plan_price_id, p.code AS plan_code, s.billing_model,
                s.currency, s.status, s.current_period_start, s.current_period_end,
                pp.interval_months
           FROM public.subscriptions s
           JOIN public.plans p ON p.id = s.plan_id
           LEFT JOIN public.plan_prices pp ON pp.id = s.plan_price_id
          WHERE s.id = $1
          FOR UPDATE OF s`,
        [subscriptionId],
      );
      const sub = subRes.rows[0];
      if (!sub) {
        throw new AppError(404, 'SUBSCRIPTION_NOT_FOUND', 'Subscription not found.');
      }

      await client.query(`SELECT id FROM public.users WHERE id = $1 FOR UPDATE`, [sub.user_id]);

      let nextPlanId = sub.plan_id;
      let nextPlanCode = sub.plan_code;
      let nextStatus = sub.status;
      let nextPeriodEnd = sub.current_period_end;
      const now = new Date();

      if (input.action === 'CHANGE_PLAN') {
        if (!input.planCode) {
          throw new AppError(400, 'PLAN_CODE_REQUIRED', 'planCode is required for CHANGE_PLAN.');
        }
        const pRes = await client.query<{ id: string; code: string }>(
          `SELECT id, code FROM public.plans WHERE code = $1 AND status = 'ACTIVE'`,
          [input.planCode],
        );
        if (!pRes.rows[0]) {
          throw new AppError(404, 'PLAN_NOT_FOUND', 'Target plan not found.');
        }
        nextPlanId = pRes.rows[0].id;
        nextPlanCode = pRes.rows[0].code;
      } else if (input.action === 'EXTEND_EXPIRY') {
        if (!input.extendDays || input.extendDays <= 0) {
          throw new AppError(
            400,
            'POSITIVE_EXTEND_DAYS_REQUIRED',
            'extendDays must be a positive integer for EXTEND_EXPIRY.',
          );
        }
        const anchorMs = Math.max(now.getTime(), sub.current_period_end.getTime());
        nextPeriodEnd = new Date(anchorMs + input.extendDays * 86_400_000);
        if (sub.status === 'EXPIRED' || sub.status === 'PAST_DUE') {
          const conflictingLive = await client.query<{ id: string }>(
            `SELECT id FROM public.subscriptions
              WHERE user_id = $1 AND status IN ('ACTIVE', 'PAST_DUE') AND id <> $2`,
            [sub.user_id, sub.id],
          );
          if ((conflictingLive.rowCount ?? 0) === 0) {
            nextStatus = 'ACTIVE';
          }
        }
      } else if (input.action === 'CANCEL_SUBSCRIPTION') {
        nextStatus = 'CANCELLED';
      } else if (input.action === 'EXPIRE_NOW') {
        nextStatus = 'EXPIRED';
        const clampedEnd = new Date(
          Math.max(sub.current_period_start.getTime() + 1000, now.getTime() - 1000),
        );
        if (clampedEnd.getTime() < sub.current_period_end.getTime()) {
          nextPeriodEnd = clampedEnd;
        }
      } else if (input.action === 'SUSPEND_SUBSCRIPTION') {
        nextStatus = 'SUSPENDED';
      } else if (input.action === 'REACTIVATE_SUBSCRIPTION') {
        const conflictingLive = await client.query<{ id: string }>(
          `SELECT id FROM public.subscriptions
            WHERE user_id = $1 AND status IN ('ACTIVE', 'PAST_DUE') AND id <> $2`,
          [sub.user_id, sub.id],
        );
        if ((conflictingLive.rowCount ?? 0) > 0) {
          throw new AppError(
            409,
            'ANOTHER_LIVE_SUBSCRIPTION_EXISTS',
            'Customer already has another live ACTIVE or PAST_DUE subscription.',
          );
        }
        nextStatus = 'ACTIVE';
        if (nextPeriodEnd.getTime() <= now.getTime()) {
          const bonusDays = input.extendDays && input.extendDays > 0 ? input.extendDays : 30;
          nextPeriodEnd = new Date(now.getTime() + bonusDays * 86_400_000);
        }
      }

      const nextBillingModel =
        nextPlanCode === 'FREE' && sub.billing_model === 'RECURRING'
          ? 'TRIAL'
          : sub.billing_model;
      const clearAutoRenew =
        nextStatus === 'CANCELLED' ||
        nextStatus === 'EXPIRED' ||
        nextStatus === 'SUSPENDED' ||
        nextBillingModel !== 'RECURRING';

      let nextPlanPriceId = sub.plan_price_id;
      if (input.action === 'CHANGE_PLAN') {
        if (nextPlanCode === 'FREE') {
          nextPlanPriceId = null;
        } else {
          const matchedPrice = await client.query<{ id: string }>(
            `SELECT id
               FROM public.plan_prices
              WHERE plan_id = $1
                AND currency = $2
                AND billing_model = $3
                AND interval_months = $4
                AND is_active = TRUE
              LIMIT 1`,
            [
              nextPlanId,
              sub.currency.trim(),
              nextBillingModel === 'TRIAL' ? 'FIXED_DURATION' : nextBillingModel,
              sub.interval_months && sub.interval_months > 0 ? sub.interval_months : 1,
            ],
          );
          nextPlanPriceId = matchedPrice.rows[0]?.id ?? null;
        }
      }

      await client.query(
        `UPDATE public.subscriptions
            SET plan_id = $2,
                plan_price_id = $3,
                billing_model = $4::varchar,
                status = $5::varchar,
                current_period_end = $6,
                grace_period_ends_at = CASE WHEN $5::varchar = 'ACTIVE' THEN NULL ELSE grace_period_ends_at END,
                auto_renew_authorized = CASE WHEN $7::boolean THEN FALSE ELSE auto_renew_authorized END,
                cancelled_at = CASE WHEN $5::varchar = 'CANCELLED' THEN COALESCE(cancelled_at, NOW()) ELSE cancelled_at END,
                expired_at = CASE WHEN $5::varchar = 'EXPIRED' THEN COALESCE(expired_at, NOW()) ELSE expired_at END
          WHERE id = $1`,
        [
          sub.id,
          nextPlanId,
          nextPlanPriceId,
          nextBillingModel,
          nextStatus,
          nextPeriodEnd,
          clearAutoRenew,
        ],
      );

      await client.query(
        `INSERT INTO public.subscription_events (
           id, subscription_id, user_id, event_type, from_status, to_status,
           period_end_before, period_end_after, metadata
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)`,
        [
          uuidv7(),
          sub.id,
          sub.user_id,
          `ADMIN_${input.action}`,
          sub.status,
          nextStatus,
          sub.current_period_end,
          nextPeriodEnd,
          JSON.stringify({
            action: input.action,
            planCodeBefore: sub.plan_code,
            planCodeAfter: nextPlanCode,
            justification: input.justification,
          }),
        ],
      );

      const entitlements = await recompileEntitlementsAndLicenseInsideTx(
        client,
        sub.user_id,
        `ADMIN_${input.action}`,
      );

      if (!entitlements.canExecuteNewTrades) {
        await client.query(
          `UPDATE public.trading_configurations
              SET auto_trade_enabled = FALSE
            WHERE user_id = $1 AND auto_trade_enabled = TRUE`,
          [sub.user_id],
        );

        const cancelledJobsRes = await client.query<{ id: string; prev_status: string }>(
          `WITH pre_exec AS (
             SELECT id, status AS prev_status
               FROM public.execution_jobs
              WHERE user_id = $1
                AND job_type IN ('START_AUTO_TRADE', 'APPLY_CONFIG')
                AND status IN ('CREATED', 'QUEUED', 'DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
              FOR UPDATE
           )
           UPDATE public.execution_jobs j
              SET status = 'CANCELLED',
                  safe_error_message = 'Subscription restricted by administrator'
             FROM pre_exec
            WHERE j.id = pre_exec.id
            RETURNING j.id, pre_exec.prev_status`,
          [sub.user_id],
        );
        for (const cj of cancelledJobsRes.rows) {
          await client.query(
            `INSERT INTO public.execution_job_events (
               id, job_id, user_id, from_status, to_status, actor_type, reason
             )
             VALUES ($1, $2, $3, $4, 'CANCELLED', 'ADMIN', 'Subscription restricted by administrator')`,
            [uuidv7(), cj.id, sub.user_id, cj.prev_status],
          );
        }
      }

      const auditRow = await appendAuditLog(client, {
        actorUserId: adminUserId,
        actorRole: adminRole,
        tenantUserId: sub.user_id,
        action: `ADMIN_SUBSCRIPTION_${input.action}`,
        targetType: 'subscription',
        targetId: sub.id,
        reason: input.justification,
        beforeState: {
          planCode: sub.plan_code,
          status: sub.status,
          currentPeriodEnd: sub.current_period_end.toISOString(),
        },
        afterState: {
          planCode: nextPlanCode,
          status: nextStatus,
          currentPeriodEnd: nextPeriodEnd.toISOString(),
          canExecuteNewTrades: entitlements.canExecuteNewTrades,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role, target_user_id,
           action_category, action_code, target_entity, target_entity_id,
           justification, ticket_reference
         )
         VALUES ($1, $2, $3, $4, $5, 'SUBSCRIPTION_GOVERNANCE', $6, 'subscription', $7, $8, $9)`,
        [
          uuidv7(),
          auditRow.id,
          adminUserId,
          adminRole,
          sub.user_id,
          input.action,
          sub.id,
          input.justification,
          input.ticketReference ?? null,
        ],
      );

      return {
        subscriptionId: sub.id,
        userId: sub.user_id,
        planCode: nextPlanCode,
        status: nextStatus,
        currentPeriodEnd: nextPeriodEnd.toISOString(),
        entitlementVersion: entitlements.entitlementVersion,
        canExecuteNewTrades: entitlements.canExecuteNewTrades,
      };
    });
  }

  public async sweepSubscriptionExpirationsAudited(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    justification: string,
    meta: RequestMeta,
  ) {
    const expiredCount = await this.billing.sweepExpiredSubscriptions(meta.requestId);
    const result = { expiredCount };
    await withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const auditRow = await appendAuditLog(client, {
        actorUserId: adminUserId,
        actorRole: adminRole,
        tenantUserId: null,
        action: 'ADMIN_TRIGGERED_SUBSCRIPTION_EXPIRY_SWEEP',
        targetType: 'system_job',
        targetId: 'subscription_expiry_sweeper',
        reason: justification,
        afterState: result,
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role,
           action_category, action_code, target_entity, target_entity_id, justification
         )
         VALUES ($1, $2, $3, $4, 'SUBSCRIPTION_GOVERNANCE', 'SWEEP_SUBSCRIPTION_EXPIRATIONS', 'system_job', 'subscription_expiry_sweeper', $5)`,
        [uuidv7(), auditRow.id, adminUserId, adminRole, justification],
      );
    });
    return result;
  }

  public async listPayments(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    filters: { status?: string; providerCode?: string; q?: string; limit?: number },
  ) {
    const statusFilter = filters.status?.trim().toUpperCase() || null;
    const providerFilter = filters.providerCode?.trim().toUpperCase() || null;
    const escapedSearch = escapeSqlLikeWildcards((filters.q ?? '').trim().toLowerCase());
    const limit = Math.min(100, Math.max(1, filters.limit ?? 50));

    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const txRes = await client.query(
        `SELECT pt.id, pt.order_id, o.order_number, pt.user_id, u.email AS user_email,
                pt.subscription_id, pt.provider_code, pt.provider_transaction_id,
                pt.currency, pt.amount_minor, pt.status, pt.failure_code,
                pt.paid_at, pt.created_at,
                COALESCE(
                  (SELECT SUM(pr.amount_minor)
                     FROM public.payment_refunds pr
                    WHERE pr.payment_transaction_id = pt.id AND pr.status = 'SUCCEEDED'),
                  0
                ) AS refunded_minor
           FROM public.payment_transactions pt
           JOIN public.users u ON u.id = pt.user_id
           JOIN public.orders o ON o.id = pt.order_id
          WHERE ($1::varchar IS NULL OR pt.status = $1)
            AND ($2::varchar IS NULL OR pt.provider_code = $2)
            AND (
              $3 = ''
              OR u.email LIKE '%' || $3 || '%' ESCAPE '\'
              OR lower(o.order_number) LIKE '%' || $3 || '%' ESCAPE '\'
              OR lower(pt.provider_transaction_id) LIKE '%' || $3 || '%' ESCAPE '\'
            )
          ORDER BY pt.created_at DESC
          LIMIT $4`,
        [statusFilter, providerFilter, escapedSearch, limit],
      );

      return {
        payments: txRes.rows.map((r) => ({
          ...r,
          amount_minor: Number(r.amount_minor),
          refunded_minor: Number(r.refunded_minor),
        })),
      };
    });
  }

  public async listWebhookEvents(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    filters: { processingStatus?: string; providerCode?: string; limit?: number },
  ) {
    const statusFilter = filters.processingStatus?.trim().toUpperCase() || null;
    const providerFilter = filters.providerCode?.trim().toUpperCase() || null;
    const limit = Math.min(100, Math.max(1, filters.limit ?? 50));

    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const res = await client.query(
        `SELECT id, provider_code, provider_event_id, payment_transaction_id, order_id,
                event_type, signature_verified, processing_status, error_message,
                payload_sha256, received_at, processed_at
           FROM public.payment_webhook_events
          WHERE ($1::varchar IS NULL OR processing_status = $1)
            AND ($2::varchar IS NULL OR provider_code = $2)
          ORDER BY received_at DESC
          LIMIT $3`,
        [statusFilter, providerFilter, limit],
      );
      return { webhooks: res.rows };
    });
  }

  public async listLicenses(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    filters: { status?: string; q?: string; limit?: number },
  ) {
    const statusFilter = filters.status?.trim().toUpperCase() || null;
    const escapedSearch = escapeSqlLikeWildcards((filters.q ?? '').trim().toLowerCase());
    const limit = Math.min(100, Math.max(1, filters.limit ?? 50));

    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const res = await client.query(
        `SELECT l.id, l.user_id, u.email AS user_email, l.current_subscription_id,
                l.license_code, l.is_primary, l.status, l.max_devices,
                l.device_replacements_used_month, l.revoked_at, l.revoked_reason,
                l.expires_at, l.last_validated_at, l.created_at,
                (SELECT COUNT(*)::int
                   FROM public.license_activations la
                  WHERE la.license_id = l.id AND la.status = 'ACTIVE') AS active_devices_count
           FROM public.licenses l
           JOIN public.users u ON u.id = l.user_id
          WHERE ($1::varchar IS NULL OR l.status = $1)
            AND (
              $2 = ''
              OR u.email LIKE '%' || $2 || '%' ESCAPE '\'
              OR lower(l.license_code) LIKE '%' || $2 || '%' ESCAPE '\'
            )
          ORDER BY l.updated_at DESC
          LIMIT $3`,
        [statusFilter, escapedSearch, limit],
      );
      return { licenses: res.rows };
    });
  }

  /**
   * Issues or un-revokes/resets a customer's primary license synchronized to their active
   * entitlements, recording `license_events`, `audit_logs`, and `admin_actions`.
   */
  public async issueOrResetUserLicense(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    input: { targetUserId: string; unrevokeIfRevoked?: boolean; justification: string; ticketReference?: string },
    meta: RequestMeta,
  ) {
    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const uRes = await client.query<{ id: string }>(
        `SELECT id FROM public.users WHERE id = $1 FOR UPDATE`,
        [input.targetUserId],
      );
      if (!uRes.rows[0]) {
        throw new AppError(404, 'USER_NOT_FOUND', 'Target user not found.');
      }

      if (input.unrevokeIfRevoked) {
        const revLic = await client.query<{ id: string; status: string }>(
          `SELECT id, status FROM public.licenses
            WHERE user_id = $1 AND is_primary = TRUE
            FOR UPDATE`,
          [input.targetUserId],
        );
        if (revLic.rows[0]?.status === 'REVOKED') {
          await client.query(
            `UPDATE public.licenses
                SET status = 'EXPIRED',
                    revoked_at = NULL,
                    revoked_reason = NULL,
                    device_replacements_used_month = 0
              WHERE id = $1`,
            [revLic.rows[0].id],
          );
          await client.query(
            `UPDATE public.devices
                SET status = 'DEACTIVATED',
                    revoked_at = NULL,
                    deactivated_at = COALESCE(deactivated_at, NOW())
              WHERE user_id = $1 AND status = 'REVOKED'`,
            [input.targetUserId],
          );
          await client.query(
            `UPDATE public.agents
                SET status = 'OFFLINE'
              WHERE user_id = $1 AND status = 'REVOKED'`,
            [input.targetUserId],
          );
        }
      }

      const entitlements = await recompileEntitlementsAndLicenseInsideTx(
        client,
        input.targetUserId,
        'ADMIN_LICENSE_ISSUED_OR_RESET',
      );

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
        [input.targetUserId],
      );
      const lic = licRes.rows[0] ?? null;

      const auditRow = await appendAuditLog(client, {
        actorUserId: adminUserId,
        actorRole: adminRole,
        tenantUserId: input.targetUserId,
        action: 'ADMIN_LICENSE_ISSUED_OR_RESET',
        targetType: 'license',
        targetId: lic?.id ?? input.targetUserId,
        reason: input.justification,
        afterState: {
          licenseId: lic?.id ?? null,
          licenseCode: lic?.license_code ?? null,
          status: lic?.status ?? 'NO_ACTIVE_SUBSCRIPTION',
          entitlementVersion: entitlements.entitlementVersion,
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role, target_user_id,
           action_category, action_code, target_entity, target_entity_id,
           justification, ticket_reference
         )
         VALUES ($1, $2, $3, $4, $5, 'LICENSE_GOVERNANCE', 'ISSUE_OR_RESET_LICENSE', 'license', $6, $7, $8)`,
        [
          uuidv7(),
          auditRow.id,
          adminUserId,
          adminRole,
          input.targetUserId,
          lic?.id ?? input.targetUserId,
          input.justification,
          input.ticketReference ?? null,
        ],
      );

      return {
        license: lic,
        entitlementVersion: entitlements.entitlementVersion,
      };
    });
  }

  public async getMt5AndJobsOverview(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    limit = 50,
  ) {
    const safeLimit = Math.min(100, Math.max(1, limit));
    return withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
      const agentsRes = await client.query(
        `SELECT a.id, a.user_id, u.email AS user_email, a.device_id, d.device_label,
                a.agent_version, a.status, a.mt5_terminal_running, a.broker_connected,
                a.algo_trading_enabled, a.last_heartbeat_at, a.last_error_code, a.last_error_message
           FROM public.agents a
           JOIN public.users u ON u.id = a.user_id
           JOIN public.devices d ON d.id = a.device_id
          ORDER BY COALESCE(a.last_heartbeat_at, a.created_at) DESC
          LIMIT $1`,
        [safeLimit],
      );
      const mt5Res = await client.query(
        `SELECT m.id, m.user_id, u.email AS user_email, m.mt5_login, m.broker_name,
                m.broker_server, m.account_mode, m.status, m.connection_state,
                m.latest_balance, m.latest_equity, m.floating_pnl, m.daily_dd_pct,
                m.open_bot_positions, m.last_synced_at,
                tc.auto_trade_enabled, tc.strategy_method, tc.kill_switch_latched
           FROM public.mt5_accounts m
           JOIN public.users u ON u.id = m.user_id
           LEFT JOIN public.trading_configurations tc ON tc.mt5_account_id = m.id
          WHERE m.status <> 'UNBOUND'
          ORDER BY COALESCE(m.last_synced_at, m.created_at) DESC
          LIMIT $1`,
        [safeLimit],
      );
      const problemJobsRes = await client.query(
        `SELECT j.id, j.user_id, u.email AS user_email, j.mt5_account_id, m.mt5_login,
                j.job_type, j.status, j.attempt_count, j.reconciliation_required,
                j.error_code, j.safe_error_message, j.created_at, j.started_at, j.completed_at
           FROM public.execution_jobs j
           JOIN public.users u ON u.id = j.user_id
           JOIN public.mt5_accounts m ON m.id = j.mt5_account_id
          WHERE j.status IN ('FAILED', 'UNKNOWN', 'EXECUTING')
             OR j.reconciliation_required = TRUE
          ORDER BY
            CASE WHEN j.status = 'UNKNOWN' THEN 0 WHEN j.status = 'FAILED' THEN 1 ELSE 2 END ASC,
            j.created_at DESC
          LIMIT $1`,
        [safeLimit],
      );

      return {
        agents: agentsRes.rows,
        mt5Accounts: mt5Res.rows,
        attentionJobs: problemJobsRes.rows,
      };
    });
  }

  public async getSystemHealth(adminUserId: string, adminRole: PrivilegedActorRole) {
    const startMs = Date.now();
    const [safetyPolicy, auditVerification] = await Promise.all([
      getGlobalTradingSafetyPolicy(this.pool),
      verifyAuditHashChain(this.pool),
    ]);

    const runtime = await withPrivilegedContext(
      this.pool,
      adminRole,
      adminUserId,
      async ({ client }) => {
        await client.query('SELECT 1');
        const dbLatencyMs = Date.now() - startMs;

        const countsRes = await client.query<{
          online_agents: number;
          stale_agents: number;
          unknown_jobs: number;
          quarantined_webhooks: number;
          pending_notifications: number;
        }>(
          `SELECT
             (SELECT COUNT(*)::int FROM public.agents
               WHERE status = 'ONLINE' AND last_heartbeat_at >= NOW() - INTERVAL '120 seconds') AS online_agents,
             (SELECT COUNT(*)::int FROM public.agents
               WHERE status = 'ONLINE' AND (last_heartbeat_at IS NULL OR last_heartbeat_at < NOW() - INTERVAL '120 seconds')) AS stale_agents,
             (SELECT COUNT(*)::int FROM public.execution_jobs WHERE status = 'UNKNOWN') AS unknown_jobs,
             (SELECT COUNT(*)::int FROM public.payment_webhook_events WHERE processing_status = 'QUARANTINED_MISMATCH') AS quarantined_webhooks,
             (SELECT COUNT(*)::int FROM public.notifications WHERE status = 'PENDING') AS pending_notifications`,
        );

        const row = countsRes.rows[0]!;
        return {
          dbLatencyMs,
          onlineAgents: row.online_agents,
          staleAgents: row.stale_agents,
          unknownJobs: row.unknown_jobs,
          quarantinedWebhooks: row.quarantined_webhooks,
          pendingNotifications: row.pending_notifications,
        };
      },
    );

    const status =
      !auditVerification.valid
        ? 'CRITICAL'
        : runtime.unknownJobs > 0 || runtime.quarantinedWebhooks > 0
          ? 'DEGRADED_ATTENTION'
          : 'HEALTHY';

    return {
      status,
      serverTime: new Date().toISOString(),
      uptimeSeconds: Math.floor(process.uptime()),
      database: {
        connected: true,
        latencyMs: runtime.dbLatencyMs,
      },
      auditChain: auditVerification,
      workersAndQueues: {
        onlineAgents: runtime.onlineAgents,
        staleAgents: runtime.staleAgents,
        unknownReconciliationJobs: runtime.unknownJobs,
        quarantinedWebhooks: runtime.quarantinedWebhooks,
        pendingNotifications: runtime.pendingNotifications,
      },
      globalSafetyPolicy: safetyPolicy,
    };
  }

  public async getSafetyLimits() {
    return getGlobalTradingSafetyPolicy(this.pool);
  }

  public async updateSafetyLimits(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    input: UpdateGlobalSafetyInput,
    meta: RequestMeta,
  ) {
    return updateGlobalTradingSafetyPolicy(this.pool, {
      adminUserId,
      adminRole,
      input,
      ipAddress: meta.ipAddress,
      userAgent: meta.userAgent,
      requestId: meta.requestId,
    });
  }

  public async listAuditLogs(
    adminUserId: string,
    adminRole: PrivilegedActorRole,
    filters: { action?: string; actorRole?: string; targetUserId?: string; limit?: number },
  ) {
    const actionFilter = filters.action?.trim().toUpperCase() || null;
    const roleFilter = filters.actorRole?.trim().toUpperCase() || null;
    const targetUserFilter = filters.targetUserId?.trim() || null;
    const limit = Math.min(200, Math.max(1, filters.limit ?? 60));

    const [chainStatus, entries] = await Promise.all([
      verifyAuditHashChain(this.pool),
      withPrivilegedContext(this.pool, adminRole, adminUserId, async ({ client }) => {
        const res = await client.query(
          `SELECT a.id, a.seq_no, a.actor_user_id, u.email AS actor_email,
                  a.actor_role, a.tenant_user_id, a.action, a.target_type, a.target_id,
                  a.reason, a.before_state, a.after_state, a.metadata,
                  a.ip_address, a.request_id, btrim(a.prev_hash) AS prev_hash,
                  btrim(a.entry_hash) AS entry_hash, a.created_at,
                  aa.action_category AS admin_action_category,
                  aa.action_code AS admin_action_code,
                  aa.ticket_reference
             FROM public.audit_logs a
             LEFT JOIN public.users u ON u.id = a.actor_user_id
             LEFT JOIN public.admin_actions aa ON aa.audit_log_id = a.id
            WHERE ($1::varchar IS NULL OR a.action = $1)
              AND ($2::varchar IS NULL OR a.actor_role = $2)
              AND ($3::uuid IS NULL OR a.tenant_user_id = $3)
            ORDER BY a.seq_no DESC
            LIMIT $4`,
          [actionFilter, roleFilter, targetUserFilter, limit],
        );
        return res.rows.map((r) => ({
          ...r,
          seq_no: Number(r.seq_no),
        }));
      }),
    ]);

    return {
      chainVerification: chainStatus,
      entries,
    };
  }

  public async publishAgentRelease(
    adminUserId: string,
    input: AdminPublishReleaseInput,
    meta: RequestMeta,
  ) {
    const trimmedUrl = input.downloadUrl.trim();
    if (trimmedUrl !== '/api/v1/releases/download-installer') {
      let parsed: URL;
      try {
        parsed = new URL(trimmedUrl);
      } catch {
        throw new AppError(400, 'INVALID_RELEASE_DOWNLOAD_URL', 'Invalid release downloadUrl.');
      }
      if (parsed.protocol !== 'https:') {
        throw new AppError(
          400,
          'INSECURE_RELEASE_DOWNLOAD_URL',
          'Agent release downloadUrl must use https:// or /api/v1/releases/download-installer.',
        );
      }
    }

    return withPrivilegedContext(this.pool, 'SUPER_ADMIN', adminUserId, async ({ client }) => {
      const existingVer = await client.query<{ id: string }>(
        `SELECT id FROM public.agent_releases WHERE version = $1 LIMIT 1`,
        [input.version],
      );
      if ((existingVer.rowCount ?? 0) > 0) {
        throw new AppError(
          409,
          'RELEASE_VERSION_ALREADY_EXISTS',
          `Agent release version ${input.version} already exists.`,
        );
      }

      await client.query(
        `UPDATE public.agent_releases SET is_active = FALSE WHERE is_active = TRUE`,
      );

      const releaseId = uuidv7();
      await client.query(
        `INSERT INTO public.agent_releases (
           id, version, min_protocol_version, download_url, sha256_checksum,
           size_bytes, ed25519_signature, release_notes, is_mandatory,
           is_active, published_by_user_id
         )
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, TRUE, $10)`,
        [
          releaseId,
          input.version,
          input.minProtocolVersion ?? 1,
          trimmedUrl,
          input.sha256Checksum.toLowerCase(),
          input.sizeBytes,
          input.ed25519Signature,
          input.releaseNotes,
          Boolean(input.isMandatory),
          adminUserId,
        ],
      );

      const auditRow = await appendAuditLog(client, {
        actorUserId: adminUserId,
        actorRole: 'SUPER_ADMIN',
        tenantUserId: null,
        action: 'ADMIN_AGENT_RELEASE_PUBLISHED',
        targetType: 'agent_release',
        targetId: releaseId,
        reason: input.justification,
        afterState: {
          version: input.version,
          sha256Checksum: input.sha256Checksum.toLowerCase(),
          sizeBytes: input.sizeBytes,
          isMandatory: Boolean(input.isMandatory),
        },
        ipAddress: meta.ipAddress,
        userAgent: meta.userAgent,
        requestId: meta.requestId,
      });

      await client.query(
        `INSERT INTO public.admin_actions (
           id, audit_log_id, admin_user_id, admin_role,
           action_category, action_code, target_entity, target_entity_id,
           justification, ticket_reference
         )
         VALUES ($1, $2, $3, 'SUPER_ADMIN', 'RELEASE_MANAGEMENT', 'PUBLISH_AGENT_RELEASE', 'agent_release', $4, $5, $6)`,
        [
          uuidv7(),
          auditRow.id,
          adminUserId,
          releaseId,
          input.justification,
          input.ticketReference ?? null,
        ],
      );

      return { releaseId, version: input.version };
    });
  }
}
