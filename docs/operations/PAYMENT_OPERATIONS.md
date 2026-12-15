# Payment & Billing Operations Runbook — AURA FX / APEX SNIPER SaaS

## 1. Dual-Currency & Dual-Billing Invariants

1. **Strict Currency Isolation (`BIGINT` Minor Units)**:
   - Vietnam Market: `VND` (integer đồng, 0 decimal places).
   - International Market: `USD` (integer cents, 2 decimal places).
   - Executive MRR and 30-day Net Revenue KPIs are reported separately for `VND` and `USD`—the system never guesses FX rates or mixes currencies.
2. **Billing Models**:
   - `FIXED_DURATION` (`1, 3, 6, 12` months): Supported across `STRIPE`, `PAYPAL`, `MOMO`, `VNPAY`, and `SEPAY_VIETQR`. Enforces `auto_renew_authorized = FALSE` so customers are never billed unexpectedly.
   - `RECURRING` (`1, 3, 6, 12` months): Requires explicit `recurringConsent: true` at checkout (`POST /api/v1/subscriptions/checkout`) **and** verified provider recurring capability (`STRIPE`, `PAYPAL`). Vietnamese single-order gateways (`VNPAY`, `SEPAY_VIETQR`, standard `MOMO`) automatically reject `RECURRING` checkouts with `400 PROVIDER_DOES_NOT_SUPPORT_RECURRING`.

---

## 2. Webhook Processing & Quarantine Triage

All provider webhooks land at `POST /api/v1/payments/webhook/:provider` (`stripe`, `paypal`, `momo`, `vnpay`, `sepay_vietqr`).
1. **Fail-Closed Signature Verification**: Missing provider secrets or invalid HMAC/asymmetric signatures fail immediately with `401`/`503` before mutating financial state.
2. **Idempotent Deduplication**: `payment_webhook_events` enforces `UNIQUE (provider_code, provider_event_id)` (`DELETE` revoked from `app_rw`). Concurrent or duplicate deliveries safely return `200 OK` without double-activating subscriptions or double-crediting affiliate rewards.
3. **Quarantined Webhooks (`QUARANTINED_MISMATCH`)**:
   - If a valid signed webhook arrives whose amount or currency does not match the recorded `orders` row, the webhook is stored with `processing_status = 'QUARANTINED_MISMATCH'` and **does not** activate the subscription.
   - Operators inspect quarantined events in Admin Console -> *Payments & Webhooks* (`GET /api/v1/admin/webhooks?processingStatus=QUARANTINED_MISMATCH`) and reconcile against the merchant portal before taking audited administrative action.

---

## 3. Refunds & 15% Affiliate Time-Extension Clawback

- **Issuing an Audited Refund (`SUPER_ADMIN` + TOTP 2FA)**:
  - `POST /api/v1/admin/payments/:id/refund` with `amountMinor` (up to remaining unrefunded captured total), `reason`, `idempotencyKey`, and mandatory administrative `justification`.
  - Records a `payment_refunds` row, transitions full refunds to `REFUNDED` on both `payment_transactions` and `subscriptions` (revoking active trading entitlements on the refunded order), and triggers **Affiliate Time Clawback**:
    1. **Stage 1**: Deducts proportional unredeemed base-seconds from the referrer's `CLAWBACK` ledger (`affiliate_credit_events`), capped strictly at `100%` of the original `EARNED` reward for that payment.
    2. **Stage 2**: If the referrer already redeemed those affiliate seconds into their own subscription (`REDEEMED`), proportionally winds back the referrer's active `subscriptions.current_period_end` (floored at `NOW()`).
- **Zero Cash Withdrawal Policy**:
  - Affiliate rewards (`15%` normalized by `plans.tier_value_weight`) are strictly non-withdrawable software duration credits (`POST /api/v1/affiliate/withdraw` is permanently blocked with `403 AFFILIATE_CASH_WITHDRAWAL_PROHIBITED`).
