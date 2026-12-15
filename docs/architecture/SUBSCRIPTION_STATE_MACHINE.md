# SUBSCRIPTION STATE MACHINE (`SUBSCRIPTION_STATE_MACHINE.md`)

- **Document ID**: `ARCH-09`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — Audit Remediated)
- **Date**: `2026-12-11`

---

## 1. Explicit 8-State Lifecycle Diagram (Including Atomic `SUPERSEDED` Transition)

To satisfy `uq_subscriptions_one_live_per_user` (`UNIQUE (user_id) WHERE status IN ('ACTIVE', 'PAST_DUE')`) when an already-active customer upgrades plans (`BASIC -> PRO`) or switches billing models (`FIXED_DURATION -> RECURRING`), `SUPERSEDED` records clean contract replacement without ambiguity:

```mermaid
stateDiagram-v2
    [*] --> PENDING: Checkout order created (awaiting verified webhook)
    PENDING --> ACTIVE: Verified PAYMENT_SUCCEEDED webhook\n(after superseding any prior ACTIVE/PAST_DUE row)
    PENDING --> CANCELLED: Checkout abandoned / order expired

    ACTIVE --> ACTIVE: Same-contract renewal / Fixed top-up / 15% Affiliate extension
    ACTIVE --> SUPERSEDED: Customer upgrades plan or switches Fixed <-> Recurring\n(superseded_by_subscription_id linked; unused value carried over)
    ACTIVE --> PAST_DUE: Recurring renewal charge failed\n(grace_period_ends_at = NOW() + grace_period_days)
    ACTIVE --> CANCELLED: Immediate termination\n(Note: cancel_at_period_end=true stays ACTIVE until period end!)
    ACTIVE --> EXPIRED: current_period_end <= NOW()
    ACTIVE --> SUSPENDED: Audited Admin suspension
    ACTIVE --> REFUNDED: Full refund processed & access revoked

    PAST_DUE --> ACTIVE: Retry payment succeeded within grace window
    PAST_DUE --> SUPERSEDED: Replaced by new paid checkout order
    PAST_DUE --> EXPIRED: grace_period_ends_at <= NOW()
    PAST_DUE --> CANCELLED: Customer cancels during grace window
    PAST_DUE --> SUSPENDED: Audited Admin suspension

    SUSPENDED --> ACTIVE: Audited Admin reactivation (current_period_end > NOW())
    SUSPENDED --> EXPIRED: Period elapsed while suspended

    EXPIRED --> ACTIVE: Re-activated on same contract or replaced by new subscription
    SUPERSEDED --> [*]
    REFUNDED --> [*]
```

---

## 2. Deterministic Supersession Ordering & Unused Prepaid Carry-Over (`HIGH-03` Remediated)

When a user with an existing `old_sub` (`status IN ('ACTIVE', 'PAST_DUE')`) completes a verified payment for a new plan or billing model (`new_sub` currently in `PENDING`):

1. **Step 1 — Lock & Compute Remaining Prepaid Credit**:
   - Lock `users` and `old_sub` `FOR UPDATE`.
   - Compute `remaining_old_sec = GREATEST(0, EXTRACT(EPOCH FROM (old_sub.current_period_end - NOW()))::BIGINT)` (only if `old_sub.status == 'ACTIVE'` and `old_sub.billing_model != 'TRIAL'`).
   - Convert unused time across plan weights fairly using `plans.tier_value_weight` (`BASIC = 100`, `PRO = 200`):
     $$\text{carryover\_new\_sec} = \left\lfloor \frac{\text{remaining\_old\_sec} \times P_{\text{old}}.\text{tier\_value\_weight}}{P_{\text{new}}.\text{tier\_value\_weight}} \right\rfloor$$
     *(Example: Customer has `10 days` left on `BASIC` [`weight 100`] and buys `PRO 30d` [`weight 200`] -> receives `30d + 5d = 35 days` of `PRO`, forfeiting zero prepaid value!)*
2. **Step 2 — Transition `old_sub` to `SUPERSEDED` FIRST**:
   - `UPDATE subscriptions SET status = 'SUPERSEDED', auto_renew_authorized = FALSE, superseded_by_subscription_id = new_sub.id WHERE id = old_sub.id;`
   - If `old_sub` had an active external recurring mandate (`provider_subscription_ref IS NOT NULL`), enqueue/execute `adapter.cancelRecurringPayment(old_sub.provider_subscription_ref)`.
   - Because `old_sub.status` is now `'SUPERSEDED'` (outside `('ACTIVE', 'PAST_DUE')`), the partial unique index `uq_subscriptions_one_live_per_user` is immediately free!
3. **Step 3 — Activate `new_sub` & Preserve Persistent Tenant `License`**:
   - `UPDATE subscriptions SET status = 'ACTIVE', current_period_start = NOW(), current_period_end = NOW() + (purchased_sec + carryover_new_sec) * INTERVAL '1 second' WHERE id = new_sub.id;`
   - Update `licenses SET current_subscription_id = new_sub.id, status = 'ACTIVE', max_devices = new_quota, expires_at = new_sub.current_period_end` + append `license_events` (`PLAN_UPGRADED` / `BILLING_MODEL_SWITCHED`) + compile new `subscription_entitlement_snapshots` (`entitlement_version + 1`).

---

## 3. Non-Negotiable Database Constraints on `subscriptions`

1. `CHECK (status IN ('PENDING', 'ACTIVE', 'PAST_DUE', 'CANCELLED', 'EXPIRED', 'SUSPENDED', 'REFUNDED', 'SUPERSEDED'))`
2. `CHECK ((billing_model NOT IN ('FIXED_DURATION', 'TRIAL')) OR (auto_renew_authorized = FALSE))`
3. `CHECK ((auto_renew_authorized = FALSE) OR (billing_model = 'RECURRING' AND recurring_consent_at IS NOT NULL))`
4. `UNIQUE (user_id) WHERE status IN ('ACTIVE', 'PAST_DUE')`
5. `UNIQUE (payment_provider_id, provider_subscription_ref) WHERE provider_subscription_ref IS NOT NULL`
