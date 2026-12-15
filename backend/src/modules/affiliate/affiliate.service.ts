import pg from 'pg';
import { AppError } from '../../common/errors.ts';
import { appendAuditLog } from '../../db/audit.ts';
import { withPrivilegedContext, withTenantContext } from '../../db/client.ts';
import { uuidv7 } from '../../db/schema/utils.ts';
import { recompileEntitlementsAndLicenseInsideTx } from '../entitlements/entitlement.service.ts';

export interface AffiliateTimeCreditResult {
  credited: boolean;
  referrerUserId: string | null;
  earnedBaseSeconds: number;
}

export function computeAffiliateEarnedBaseSeconds(
  paidDurationDays: number,
  buyerPlanTierValueWeight: number,
): bigint {
  if (paidDurationDays <= 0 || buyerPlanTierValueWeight <= 0) {
    return 0n;
  }
  const paidSec = BigInt(paidDurationDays) * 86_400n;
  return (paidSec * 15n * BigInt(buyerPlanTierValueWeight)) / 10_000n;
}

export class AffiliateService {
  private readonly pool: pg.Pool;

  constructor(pool: pg.Pool) {
    this.pool = pool;
  }

  public async creditReferrerOnVerifiedPayment(params: {
    buyerUserId: string;
    orderId: string;
    paymentTransactionId: string;
    paidDurationDays: number;
    buyerPlanCode: string;
    buyerPlanTierValueWeight: number;
    requestId: string;
  }): Promise<AffiliateTimeCreditResult> {
    if (params.buyerPlanCode === 'FREE') {
      return { credited: false, referrerUserId: null, earnedBaseSeconds: 0 };
    }

    const earnedBaseSec = computeAffiliateEarnedBaseSeconds(
      params.paidDurationDays,
      params.buyerPlanTierValueWeight,
    );
    if (earnedBaseSec <= 0n) {
      return { credited: false, referrerUserId: null, earnedBaseSeconds: 0 };
    }

    return withPrivilegedContext(this.pool, 'SYSTEM', params.buyerUserId, async ({ client }) => {
      const buyerRes = await client.query<{ referred_by_user_id: string | null }>(
        `SELECT referred_by_user_id FROM public.users WHERE id = $1`,
        [params.buyerUserId],
      );
      const referrerId = buyerRes.rows[0]?.referred_by_user_id ?? null;
      if (!referrerId || referrerId === params.buyerUserId) {
        return { credited: false, referrerUserId: null, earnedBaseSeconds: 0 };
      }

      const existing = await client.query<{ id: string }>(
        `SELECT id FROM public.affiliate_credit_events
          WHERE source_payment_transaction_id = $1 AND event_type = 'EARNED'
          LIMIT 1`,
        [params.paymentTransactionId],
      );
      if ((existing.rowCount ?? 0) > 0) {
        return {
          credited: false,
          referrerUserId: referrerId,
          earnedBaseSeconds: Number(earnedBaseSec),
        };
      }

      const profRes = await client.query<{ affiliate_extension_seconds_available: string }>(
        `SELECT affiliate_extension_seconds_available
           FROM public.user_profiles
          WHERE user_id = $1
          FOR UPDATE`,
        [referrerId],
      );
      if (profRes.rowCount === 0) {
        return { credited: false, referrerUserId: null, earnedBaseSeconds: 0 };
      }

      const currentBalance = BigInt(profRes.rows[0]!.affiliate_extension_seconds_available);
      const nextBalance = currentBalance + earnedBaseSec;

      await client.query(
        `UPDATE public.user_profiles
            SET affiliate_extension_seconds_available = $2
          WHERE user_id = $1`,
        [referrerId, nextBalance.toString()],
      );

      await client.query(
        `INSERT INTO public.affiliate_credit_events (
           id, user_id, referred_user_id, source_order_id, source_payment_transaction_id,
           event_type, delta_base_seconds, applied_extension_seconds, balance_after_base_seconds, metadata
         )
         VALUES ($1, $2, $3, $4, $5, 'EARNED', $6, 0, $7, $8::jsonb)`,
        [
          uuidv7(),
          referrerId,
          params.buyerUserId,
          params.orderId,
          params.paymentTransactionId,
          earnedBaseSec.toString(),
          nextBalance.toString(),
          JSON.stringify({
            commissionPct: 15,
            policy: 'TIME_EXTENSION_ONLY_NON_WITHDRAWABLE',
            buyerPlanCode: params.buyerPlanCode,
            buyerPlanTierValueWeight: params.buyerPlanTierValueWeight,
            paidDurationDays: params.paidDurationDays,
          }),
        ],
      );

      await appendAuditLog(client, {
        actorUserId: null,
        actorRole: 'SYSTEM',
        tenantUserId: referrerId,
        action: 'AFFILIATE_TIME_CREDIT_EARNED',
        targetType: 'affiliate_credit',
        targetId: params.paymentTransactionId,
        afterState: {
          referredUserId: params.buyerUserId,
          earnedBaseSeconds: Number(earnedBaseSec),
          balanceAfterBaseSeconds: Number(nextBalance),
        },
        requestId: params.requestId,
      });

      return {
        credited: true,
        referrerUserId: referrerId,
        earnedBaseSeconds: Number(earnedBaseSec),
      };
    });
  }

  public async redeemTimeExtension(params: {
    userId: string;
    redeemBaseSeconds?: number;
    targetPlanCode?: 'BASIC' | 'PRO';
    ipAddress: string;
    userAgent: string;
    requestId: string;
  }): Promise<{
    redeemedBaseSeconds: number;
    extensionSecondsAdded: number;
    remainingBaseSeconds: number;
    subscriptionId: string;
    planCode: string;
    newPeriodEnd: string;
    entitlementVersion: number;
  }> {
    return withTenantContext(this.pool, params.userId, async ({ client }) => {
      const profRes = await client.query<{
        affiliate_extension_seconds_available: string;
        preferred_currency: 'VND' | 'USD';
      }>(
        `SELECT affiliate_extension_seconds_available, preferred_currency
           FROM public.user_profiles
          WHERE user_id = $1
          FOR UPDATE`,
        [params.userId],
      );
      const availableBaseSec = BigInt(
        profRes.rows[0]?.affiliate_extension_seconds_available ?? '0',
      );
      const preferredCurrency = profRes.rows[0]?.preferred_currency ?? 'VND';

      if (availableBaseSec <= 0n) {
        throw new AppError(
          422,
          'INSUFFICIENT_AFFILIATE_TIME_BALANCE',
          'No affiliate time-extension balance is available to redeem.',
        );
      }

      const toRedeemBaseSec =
        params.redeemBaseSeconds !== undefined ? BigInt(params.redeemBaseSeconds) : availableBaseSec;
      if (toRedeemBaseSec <= 0n || toRedeemBaseSec > availableBaseSec) {
        throw new AppError(
          422,
          'INVALID_AFFILIATE_REDEEM_AMOUNT',
          'Requested affiliate time exceeds available balance.',
        );
      }

      const liveSubRes = await client.query<{
        id: string;
        plan_id: string;
        plan_code: string;
        tier_value_weight: number;
        billing_model: string;
        status: string;
        currency: string;
        current_period_end: Date;
      }>(
        `SELECT s.id, s.plan_id, p.code AS plan_code, p.tier_value_weight,
                s.billing_model, s.status, s.currency, s.current_period_end
           FROM public.subscriptions s
           JOIN public.plans p ON p.id = s.plan_id
          WHERE s.user_id = $1 AND s.status IN ('ACTIVE', 'PAST_DUE')
          FOR UPDATE OF s`,
        [params.userId],
      );

      const liveSub = liveSubRes.rows[0] ?? null;
      let targetSubId: string;
      let targetPlanCode: string;
      let extensionSecondsAdded: bigint;
      let newPeriodEnd: Date;

      if (liveSub && liveSub.plan_code !== 'FREE') {
        if (params.targetPlanCode && params.targetPlanCode !== liveSub.plan_code) {
          throw new AppError(
            422,
            'TARGET_PLAN_MISMATCH_WITH_ACTIVE_SUBSCRIPTION',
            `Active subscription is on plan ${liveSub.plan_code}; affiliate time extends your current active plan.`,
          );
        }

        targetSubId = liveSub.id;
        targetPlanCode = liveSub.plan_code;
        extensionSecondsAdded = (toRedeemBaseSec * 100n) / BigInt(liveSub.tier_value_weight);
        if (extensionSecondsAdded <= 0n) {
          throw new AppError(
            422,
            'REDEEM_AMOUNT_TOO_SMALL',
            'Requested affiliate seconds convert to 0 seconds on the target plan.',
          );
        }

        const baseAnchorMs = Math.max(Date.now(), liveSub.current_period_end.getTime());
        newPeriodEnd = new Date(baseAnchorMs + Number(extensionSecondsAdded) * 1000);

        await client.query(
          `UPDATE public.subscriptions
              SET status = 'ACTIVE',
                  grace_period_ends_at = NULL,
                  current_period_end = $2
            WHERE id = $1`,
          [targetSubId, newPeriodEnd],
        );

        await client.query(
          `INSERT INTO public.subscription_events (
             id, subscription_id, user_id, event_type, from_status, to_status,
             period_end_before, period_end_after, metadata
           )
           VALUES ($1, $2, $3, 'AFFILIATE_TIME_EXTENDED', $4, 'ACTIVE', $5, $6, $7::jsonb)`,
          [
            uuidv7(),
            targetSubId,
            params.userId,
            liveSub.status,
            liveSub.current_period_end,
            newPeriodEnd,
            JSON.stringify({
              redeemedBaseSeconds: Number(toRedeemBaseSec),
              extensionSecondsAdded: Number(extensionSecondsAdded),
            }),
          ],
        );
      } else {
        const chosenPlanCode = params.targetPlanCode ?? 'BASIC';
        const planRes = await client.query<{ id: string; code: string; tier_value_weight: number }>(
          `SELECT id, code, tier_value_weight FROM public.plans WHERE code = $1`,
          [chosenPlanCode],
        );
        const plan = planRes.rows[0]!;
        targetPlanCode = plan.code;
        extensionSecondsAdded = (toRedeemBaseSec * 100n) / BigInt(plan.tier_value_weight);
        if (extensionSecondsAdded <= 0n) {
          throw new AppError(
            422,
            'REDEEM_AMOUNT_TOO_SMALL',
            'Requested affiliate seconds convert to 0 seconds on the target plan.',
          );
        }

        targetSubId = uuidv7();
        const now = new Date();
        newPeriodEnd = new Date(now.getTime() + Number(extensionSecondsAdded) * 1000);

        await client.query(
          `INSERT INTO public.subscriptions (
             id, user_id, plan_id, billing_model, status, currency,
             auto_renew_authorized, current_period_start, current_period_end
           )
           VALUES ($1, $2, $3, 'FIXED_DURATION', 'PENDING', $4, FALSE, $5, $6)`,
          [targetSubId, params.userId, plan.id, preferredCurrency, now, newPeriodEnd],
        );

        if (liveSub) {
          await client.query(
            `UPDATE public.subscriptions
                SET status = 'SUPERSEDED',
                    auto_renew_authorized = FALSE,
                    superseded_by_subscription_id = $2
              WHERE id = $1`,
            [liveSub.id, targetSubId],
          );
          await client.query(
            `INSERT INTO public.subscription_events (
               id, subscription_id, user_id, event_type, from_status, to_status,
               period_end_before, period_end_after, metadata
             )
             VALUES ($1, $2, $3, 'SUBSCRIPTION_SUPERSEDED', $4, 'SUPERSEDED', $5, $5, $6::jsonb)`,
            [
              uuidv7(),
              liveSub.id,
              params.userId,
              liveSub.status,
              liveSub.current_period_end,
              JSON.stringify({ supersededBySubscriptionId: targetSubId }),
            ],
          );
        }

        await client.query(
          `UPDATE public.subscriptions SET status = 'ACTIVE' WHERE id = $1`,
          [targetSubId],
        );

        await client.query(
          `INSERT INTO public.subscription_events (
             id, subscription_id, user_id, event_type, from_status, to_status,
             period_end_before, period_end_after, metadata
           )
           VALUES ($1, $2, $3, 'ACTIVATED_VIA_AFFILIATE_TIME', 'PENDING', 'ACTIVE', NULL, $4, $5::jsonb)`,
          [
            uuidv7(),
            targetSubId,
            params.userId,
            newPeriodEnd,
            JSON.stringify({
              redeemedBaseSeconds: Number(toRedeemBaseSec),
              extensionSecondsAdded: Number(extensionSecondsAdded),
            }),
          ],
        );
      }

      const remainingBaseSec = availableBaseSec - toRedeemBaseSec;
      await client.query(
        `UPDATE public.user_profiles
            SET affiliate_extension_seconds_available = $2
          WHERE user_id = $1`,
        [params.userId, remainingBaseSec.toString()],
      );

      await client.query(
        `INSERT INTO public.affiliate_credit_events (
           id, user_id, target_subscription_id, event_type,
           delta_base_seconds, applied_extension_seconds, balance_after_base_seconds, metadata
         )
         VALUES ($1, $2, $3, 'REDEEMED', $4, $5, $6, $7::jsonb)`,
        [
          uuidv7(),
          params.userId,
          targetSubId,
          (-toRedeemBaseSec).toString(),
          extensionSecondsAdded.toString(),
          remainingBaseSec.toString(),
          JSON.stringify({ targetPlanCode }),
        ],
      );

      const compiled = await recompileEntitlementsAndLicenseInsideTx(
        client,
        params.userId,
        'AFFILIATE_TIME_EXTENDED',
      );

      await appendAuditLog(client, {
        actorUserId: params.userId,
        actorRole: 'USER',
        tenantUserId: params.userId,
        action: 'AFFILIATE_TIME_EXTENSION_REDEEMED',
        targetType: 'subscription',
        targetId: targetSubId,
        afterState: {
          redeemedBaseSeconds: Number(toRedeemBaseSec),
          extensionSecondsAdded: Number(extensionSecondsAdded),
          remainingBaseSeconds: Number(remainingBaseSec),
          newPeriodEnd: newPeriodEnd.toISOString(),
        },
        ipAddress: params.ipAddress,
        userAgent: params.userAgent,
        requestId: params.requestId,
      });

      return {
        redeemedBaseSeconds: Number(toRedeemBaseSec),
        extensionSecondsAdded: Number(extensionSecondsAdded),
        remainingBaseSeconds: Number(remainingBaseSec),
        subscriptionId: targetSubId,
        planCode: targetPlanCode,
        newPeriodEnd: newPeriodEnd.toISOString(),
        entitlementVersion: compiled.entitlementVersion,
      };
    });
  }

  /**
   * Two-stage underflow-safe refund clawback with strict 100% cumulative cap per `source_payment_transaction_id`
   * (`HIGH-T06-01` remediated: total clawbacks across multiple partial refunds / webhooks can never exceed `originalEarnedBase`).
   */
  public async clawbackOnRefundInsidePrivilegedTx(
    client: pg.PoolClient,
    params: {
      paymentTransactionId: string;
      paymentRefundId: string;
      refundAmountMinor: bigint;
      originalTransactionAmountMinor: bigint;
      requestId: string;
    },
  ): Promise<bigint> {
    // Serialize all concurrent refund clawbacks for this payment transaction (affiliate_credit_events is strictly append-only SELECT/INSERT)
    await client.query(`SELECT id FROM public.payment_transactions WHERE id = $1 FOR UPDATE`, [
      params.paymentTransactionId,
    ]);

    const earnedRes = await client.query<{
      id: string;
      user_id: string;
      referred_user_id: string | null;
      delta_base_seconds: string;
    }>(
      `SELECT id, user_id, referred_user_id, delta_base_seconds
         FROM public.affiliate_credit_events
        WHERE source_payment_transaction_id = $1 AND event_type = 'EARNED'
        LIMIT 1`,
      [params.paymentTransactionId],
    );
    const earned = earnedRes.rows[0];
    if (!earned || params.originalTransactionAmountMinor <= 0n || params.refundAmountMinor <= 0n) {
      return 0n;
    }

    const referrerId = earned.user_id;
    const profRes = await client.query<{ affiliate_extension_seconds_available: string }>(
      `SELECT affiliate_extension_seconds_available
         FROM public.user_profiles
        WHERE user_id = $1
        FOR UPDATE`,
      [referrerId],
    );

    const existingClaw = await client.query(
      `SELECT 1 FROM public.affiliate_credit_events
        WHERE source_payment_refund_id = $1 AND event_type = 'CLAWED_BACK'`,
      [params.paymentRefundId],
    );
    if ((existingClaw.rowCount ?? 0) > 0) {
      return 0n;
    }

    const priorClawSumRes = await client.query<{ total_clawed: string }>(
      `SELECT COALESCE(SUM(ABS(delta_base_seconds)), 0)::TEXT AS total_clawed
         FROM public.affiliate_credit_events
        WHERE source_payment_transaction_id = $1 AND event_type = 'CLAWED_BACK'`,
      [params.paymentTransactionId],
    );
    const alreadyClawedBack = BigInt(priorClawSumRes.rows[0]?.total_clawed ?? '0');
    const originalEarnedBase = BigInt(earned.delta_base_seconds);
    const maxRemainingClawback =
      originalEarnedBase > alreadyClawedBack ? originalEarnedBase - alreadyClawedBack : 0n;
    if (maxRemainingClawback <= 0n) {
      return 0n;
    }

    const proRataClawback =
      (originalEarnedBase * params.refundAmountMinor) / params.originalTransactionAmountMinor;
    const clawbackBaseSec =
      proRataClawback < maxRemainingClawback ? proRataClawback : maxRemainingClawback;
    if (clawbackBaseSec <= 0n) {
      return 0n;
    }

    const currentAvail = BigInt(
      profRes.rows[0]?.affiliate_extension_seconds_available ?? '0',
    );
    const deductFromAvail = currentAvail < clawbackBaseSec ? currentAvail : clawbackBaseSec;
    const nextAvail = currentAvail - deductFromAvail;
    const remainderBaseSec = clawbackBaseSec - deductFromAvail;

    await client.query(
      `UPDATE public.user_profiles
          SET affiliate_extension_seconds_available = $2
        WHERE user_id = $1`,
      [referrerId, nextAvail.toString()],
    );

    let pulledBackSubSec = 0n;
    let affectedSubId: string | null = null;

    if (remainderBaseSec > 0n) {
      const refSubRes = await client.query<{
        id: string;
        status: string;
        current_period_start: Date;
        current_period_end: Date;
        tier_value_weight: number;
      }>(
        `SELECT s.id, s.status, s.current_period_start, s.current_period_end, p.tier_value_weight
           FROM public.subscriptions s
           JOIN public.plans p ON p.id = s.plan_id
          WHERE s.user_id = $1 AND s.status IN ('ACTIVE', 'PAST_DUE')
          FOR UPDATE OF s`,
        [referrerId],
      );
      const refSub = refSubRes.rows[0];
      if (refSub) {
        affectedSubId = refSub.id;
        pulledBackSubSec = (remainderBaseSec * 100n) / BigInt(refSub.tier_value_weight);
        const nowMs = Date.now();
        const candidateEndMs =
          refSub.current_period_end.getTime() - Number(pulledBackSubSec) * 1000;
        const shouldExpire = candidateEndMs <= nowMs;
        const minValidEndMs = refSub.current_period_start.getTime() + 1000;
        const nextEnd = new Date(Math.max(minValidEndMs, shouldExpire ? nowMs : candidateEndMs));
        const nextStatus = shouldExpire ? 'EXPIRED' : refSub.status;

        await client.query(
          `UPDATE public.subscriptions
              SET current_period_end = $2,
                  status = $3::varchar,
                  expired_at = CASE WHEN $3::varchar = 'EXPIRED' THEN NOW() ELSE expired_at END
            WHERE id = $1`,
          [refSub.id, nextEnd, nextStatus],
        );

        await recompileEntitlementsAndLicenseInsideTx(
          client,
          referrerId,
          'AFFILIATE_REFUND_CLAWBACK',
        );
      }
    }

    await client.query(
      `INSERT INTO public.affiliate_credit_events (
         id, user_id, referred_user_id, source_payment_transaction_id,
         source_payment_refund_id, target_subscription_id, event_type,
         delta_base_seconds, applied_extension_seconds, balance_after_base_seconds, metadata
       )
       VALUES ($1, $2, $3, $4, $5, $6, 'CLAWED_BACK', $7, $8, $9, $10::jsonb)`,
      [
        uuidv7(),
        referrerId,
        earned.referred_user_id,
        params.paymentTransactionId,
        params.paymentRefundId,
        affectedSubId,
        (-clawbackBaseSec).toString(),
        (-pulledBackSubSec).toString(),
        nextAvail.toString(),
        JSON.stringify({
          deductedFromUnredeemedBaseSec: Number(deductFromAvail),
          pulledBackSubscriptionSec: Number(pulledBackSubSec),
        }),
      ],
    );

    await appendAuditLog(client, {
      actorUserId: null,
      actorRole: 'SYSTEM',
      tenantUserId: referrerId,
      action: 'AFFILIATE_TIME_CLAWED_BACK',
      targetType: 'payment_refund',
      targetId: params.paymentRefundId,
      afterState: {
        clawbackBaseSec: Number(clawbackBaseSec),
        deductedFromAvailable: Number(deductFromAvail),
        pulledBackSubscriptionSec: Number(pulledBackSubSec),
      },
      requestId: params.requestId,
    });

    return clawbackBaseSec;
  }
}
