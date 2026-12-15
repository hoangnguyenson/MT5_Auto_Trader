# BILLING & PAYMENT ARCHITECTURE (`BILLING_ARCHITECTURE.md`)

- **Document ID**: `ARCH-07`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — Audit Remediated)
- **Date**: `2026-12-11`

---

## 1. Provider-Independent Billing Engine Overview

The Billing Engine is strictly decoupled from external payment gateways (`Stripe`, `PayPal`, `MoMo`, `VNPay`, `SePay`). No subscription, entitlement, or affiliate logic lives inside gateway webhook handlers.

```mermaid
flowchart LR
    CheckoutReq["Customer Checkout\n(planPriceId, currency, billingModel, providerCode)"] --> CheckoutSvc["Checkout Service\n(Validates SKU, Creates Order w/ Idempotency Key)"]
    CheckoutSvc --> Adapter["Payment Provider Adapter\n(Stripe | PayPal | MoMo | VNPay | SePay)"]
    Adapter -->|"Redirect / QR / Hosted Session"| Gateway["External Payment Gateway"]
    Gateway -->|"Signed HTTPS Webhook"| WHProc["Webhook Processor\n(Raw Body Sig Verify + Idempotency + Amount/Currency/Owner Check)"]
    WHProc --> TxMgr["Payment Transaction Manager\n(ACID PostgreSQL Transaction)"]
    TxMgr --> SubMgr["Subscription Manager\n(Activate / Renew / Supersede / Grace / Refund)"]
    TxMgr --> InvMgr["Invoice Manager\n(Immutable Invoice Snapshot)"]
    TxMgr --> AffSvc["15% Affiliate Time-Credit Engine\n(affiliate_credit_events Ledger + Clawback)"]
    SubMgr --> EntSvc["Entitlement Snapshot Compiler"]
    SubMgr --> LicSvc["Persistent License Continuity Updater"]
```

---

## 2. Dual-Currency (`VND` & `USD`) & Exact Integer Minor-Unit Rules

1. **Zero Floating-Point Money (`SEC-LOW-01` Fix)**:
   - All monetary columns (`amount_minor`, `subtotal_minor`, `discount_minor`, `tax_minor`, `total_amount_minor`, `fee_minor`) are stored as **`BIGINT` integer minor units** following ISO 4217 precision:
     - **`VND` (0 decimal places)**: `1` minor unit = `1 VND` (e.g., `1,250,000 VND` -> `1250000`).
     - **`USD` (2 decimal places)**: `1` minor unit = `1 US cent` (e.g., `\$50.00 USD` -> `5000`).
2. **Explicit Per-Currency Price Catalog (Zero Unverified Live FX Conversion)**:
   - Every commercial SKU (`B1`, `B3`, `B6`, `B12`, `P1`, `P3`, `P6`, `P12`) has **explicit, admin-approved `plan_prices` rows** in `VND` and `USD`.
   - Internal reporting columns (`reporting_amount_usd_cents`, `reporting_usd_fx_rate`) are strictly informational and never mixed with checkout or refund currency (`payment_refunds.currency === payment_transactions.currency`).

---

## 3. Dual Billing Models & Off-Session Recurring Renewal Mechanics (`HIGH-03` Remediated)

| Attribute | Model A: `RECURRING` Subscription | Model B: `FIXED_DURATION` Prepaid |
|---|---|---|
| **Supported Intervals** | `1`, `3`, `6`, `12` months | `1`, `3`, `6`, `12` months (+ optional `bonus_days`) |
| **Auto-Renewal** | `auto_renew_authorized = TRUE` **only** when `recurring_consent_at IS NOT NULL` and provider `supportsNativeRecurring == true`. | **`auto_renew_authorized = FALSE` ALWAYS** (enforced by PostgreSQL `CHECK` constraint). |
| **Provider Binding** | `subscriptions` enforces partial unique index `UNIQUE (payment_provider_id, provider_subscription_ref) WHERE provider_subscription_ref IS NOT NULL`. | `provider_subscription_ref IS NULL`. |

### Initial Checkout vs. Off-Session Cycle `2..N` Renewal Webhooks
1. **Initial Checkout (`PAYMENT_SUCCEEDED` with `orderNumber` / `orderId`)**:
   - Resolves `(order_id, user_id)` via `fn_resolve_order_tenant(order_number)`, enters `withTenantContext(user_id)`, locks `orders FOR UPDATE`, verifies `webhook.currency === order.currency` and `webhook.amount_minor === order.total_amount_minor`, transitions `orders -> PAID`, inserts `payment_transactions -> SUCCEEDED`, activates/extends/supersedes `subscriptions`, generates `invoices`, and credits 15% affiliate base-weight seconds.
2. **Off-Session Recurring Renewal (`SUBSCRIPTION_RENEWED` on Cycle `2..N` where no pre-created checkout `orders` row exists)**:
   - Resolves `(subscription_id, user_id)` via `fn_resolve_subscription_tenant_by_provider_ref(payment_provider_id, provider_subscription_ref)`, enters `withTenantContext(user_id)`, and locks `subscriptions FOR UPDATE`.
   - Verifies `subscriptions.billing_model === 'RECURRING'` and matches `(webhook.currency, webhook.amount_minor)` against the subscription's contracted `plan_prices` row (quarantining as `QUARANTINED_MISMATCH` if unexpected).
   - Deterministically creates an `orders` row with `order_type = 'RECURRING_RENEWAL'`, `status = 'PAID'`, and **`idempotency_key = 'renewal:' || provider_code || ':' || provider_transaction_id`** (`ON CONFLICT DO NOTHING` idempotent), inserts the linked `payment_transactions` and `invoices` rows, extends `subscriptions.current_period_end`, updates `licenses.expires_at`, and appends `subscription_events` + `audit_logs` in **one ACID transaction**.

---

## 4. Deterministic 15% Affiliate Time-Extension Formula, Ledger & Two-Stage Clawback (`HIGH-02` Remediated)

### 4.1 Zero-Arbitrage, Zero-Division-Safe Integer Formula
Every plan in `plans` carries an explicit positive integer **`tier_value_weight SMALLINT NOT NULL CHECK (tier_value_weight > 0)`**:
- `FREE` (7-Day Trial): `tier_value_weight = 100` (`is_paid = false`, grants `0` affiliate credits)
- `BASIC` (`$50/mo` tier): `tier_value_weight = 100`
- `PRO` (`$100/mo` tier): `tier_value_weight = 200`

1. **On Verified Paid Purchase** of paid duration $D_{\text{paid\_sec}} = \text{plan\_price.duration\_days} \times 86400$ on buyer plan $P_{\text{buyer}}$ (independent of whether payment was `VND` or `USD`, zero FX conversion needed!):
   $$\text{earned\_base\_seconds} = \left\lfloor \frac{D_{\text{paid\_sec}} \times 15 \times P_{\text{buyer}}.\text{tier\_value\_weight}}{100 \times 100} \right\rfloor$$
   - *Example 1*: Referee buys `BASIC 30d` (`weight = 100`) -> `earned_base_seconds = 388,800` (`4.5` BASIC-equivalent days).
   - *Example 2*: Referee buys `PRO 30d` (`weight = 200`) -> `earned_base_seconds = 777,600` (`9.0` BASIC-equivalent days = `4.5` PRO-equivalent days).
2. **On Redemption (`POST /api/v1/affiliate/extend-time`)** onto target plan tier $P_{\text{target}}$ (`BASIC` `weight = 100` or `PRO` `weight = 200`; if referrer is currently on `FREE` or `EXPIRED`, referrer chooses `BASIC` or `PRO` target tier, defaulting to their last paid tier or `BASIC` — **never dividing by zero!**):
   $$\text{extension\_seconds\_added} = \left\lfloor \frac{\text{redeemed\_base\_seconds} \times 100}{P_{\text{target}}.\text{tier\_value\_weight}} \right\rfloor$$
   - Redeeming `388,800` base seconds (earned from a `BASIC 30d` F1) onto a `PRO` subscription (`weight = 200`) grants `194,400s` (`+2.25 days PRO` = exact `15%` value of `$50` applied to a `$100/mo` plan — **zero tier arbitrage!**).

### 4.2 Immutable `affiliate_credit_events` Ledger & Two-Stage Refund Clawback
- Every grant, redemption, and refund clawback writes an immutable row in **`affiliate_credit_events`** (`id`, `user_id` [referrer], `referred_user_id`, `source_order_id`, `source_payment_transaction_id`, `source_payment_refund_id`, `target_subscription_id`, `event_type` [`EARNED` | `REDEEMED` | `CLAWED_BACK`], `delta_base_seconds`, `applied_extension_seconds`, `metadata`, `created_at`) with partial unique indexes:
  - `UNIQUE (source_payment_transaction_id) WHERE event_type = 'EARNED'`
  - `UNIQUE (source_payment_refund_id) WHERE event_type = 'CLAWED_BACK'`
- **Two-Stage Underflow-Safe Refund Clawback**:
  When a referred payment is refunded (`refund_ratio = refund_amount_minor / tx_amount_minor`), `clawback_base_sec` is computed from the original `EARNED` `affiliate_credit_events` row:
  1. **Stage 1 (Unredeemed Balance)**: Lock referrer's `user_profiles FOR UPDATE`. Deduct `deduct_from_avail = LEAST(user_profiles.affiliate_extension_seconds_available, clawback_base_sec)`. `affiliate_extension_seconds_available` decreases to `>= 0` (never violating `CHECK >= 0`!).
  2. **Stage 2 (Already-Redeemed Subscription Time)**: If `remainder_base_sec = clawback_base_sec - deduct_from_avail > 0` and the referrer has an `ACTIVE`/`PAST_DUE` subscription on plan $P_{\text{ref}}$, compute `revoke_sub_sec = floor(remainder_base_sec * 100 / P_ref.tier_value_weight)` and pull back `subscriptions.current_period_end = GREATEST(NOW(), current_period_end - revoke_sub_sec * INTERVAL '1 second')` (transitioning to `EXPIRED` + recompiling Entitlement Snapshot + updating `licenses.expires_at` if `current_period_end <= NOW()`). Record full `CLAWED_BACK` event in `affiliate_credit_events` and `payment_refunds.affiliate_seconds_clawed_back`.
