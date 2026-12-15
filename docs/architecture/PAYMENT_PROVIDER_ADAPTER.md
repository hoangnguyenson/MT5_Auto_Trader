# PAYMENT PROVIDER ADAPTER SPECIFICATION (`PAYMENT_PROVIDER_ADAPTER.md`)

- **Document ID**: `ARCH-08`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Honest Provider Capability Matrix (Vietnam `VND` & International `USD`)

Not every gateway supports native tokenized recurring billing in every jurisdiction. Forcing identical assumptions across Stripe and VNPay causes production failures. Our adapter interface explicitly declares capabilities per provider:

| Provider | Target Market & Currency | Merchant Entity Eligibility Note | Fixed-Duration Checkout (`1/3/6/12M`) | Native Recurring / Tokenized Auto-Debit | Programmatic Refund API | Webhook Mechanism & Verification |
|---|---|---|---|---|---|---|
| **Stripe** (`STRIPE`) | International (`USD`) | Requires supported Stripe merchant country entity (e.g., US LLC, Singapore Pte Ltd, UK/EU; **not** directly available to a Vietnam-only domestic entity without foreign/Atlas entity). | **YES** (Stripe Checkout `mode=payment`) | **YES** (Stripe Billing `mode=subscription`, `invoice.paid` / `invoice.payment_failed`) | **YES** (Full & Partial via `refunds.create`) | `Stripe-Signature` HMAC-SHA256 over `timestamp.raw_body` (`±300s` replay window). |
| **PayPal** (`PAYPAL`) | International (`USD`) | Available to Vietnam registered businesses & international entities (subject to PayPal VN commercial account rules). | **YES** (PayPal Orders v2) | **YES** (PayPal Subscriptions v1 Billing Plans) | **YES** (Captures Refund v2) | PayPal asymmetric CRC32/RSA header verification + `/v1/notifications/verify-webhook-signature`. |
| **MoMo Business** (`MOMO`) | Vietnam (`VND`) | Requires Vietnam registered enterprise/household business tax code (`MST`) & MoMo Merchant contract. | **YES** (Pay With MoMo / VietQR dynamic collection) | **CONDITIONAL** (MoMo Wallet Tokenization / Recurring API requires specific MoMo merchant approval; defaults to `FIXED_DURATION` until recurring scope is enabled). | **YES** (MoMo Refund API within provider window) | HMAC-SHA256 signature over canonical sorted parameter string using `secretKey`. |
| **VNPay** (`VNPAY`) | Vietnam (`VND`) | Requires Vietnam registered business license (`GPKD`) & VNPay Merchant contract. | **YES** (`vnp_Command=pay` ATM/QR/Domestic & Int'l Card) | **NO** (Standard VNPay gateway is one-time redirect; Token API requires special bank-by-bank approval -> expose **`FIXED_DURATION` only** on VNPay!). | **LIMITED / MANUAL** (API refund requires dedicated merchant whitelist; fallback to `PENDING_MANUAL_SETTLEMENT`). | `vnp_SecureHash` HMAC-SHA512 over sorted `vnp_*` query/body fields on IPN URL + server-to-server `querydr` check. |
| **SePay / Bank Webhook VietQR** (`SEPAY_VIETQR`) | Vietnam (`VND`) | Works with Vietnamese corporate/business bank accounts supporting official bank/SePay/Casso transaction webhook notifications. | **YES** (Dynamic VietQR with unique `order_number` transfer memo) | **NO** (`FIXED_DURATION` only; bank transfers cannot pull off-session auto-debits). | **MANUAL** (`PENDING_MANUAL_SETTLEMENT` audited bank transfer refund). | Authorization API Key / HMAC header + exact amount & `order_number` memo match + bank reference deduplication. |

---

## 2. Common TypeScript Provider Adapter Interface

```typescript
export interface ProviderCapabilities {
  readonly providerCode: 'STRIPE' | 'PAYPAL' | 'MOMO' | 'VNPAY' | 'SEPAY_VIETQR' | 'SANDBOX_SIM';
  readonly supportedCurrencies: ReadonlyArray<'VND' | 'USD'>;
  readonly supportsFixedDuration: boolean;
  readonly supportsNativeRecurring: boolean;
  readonly supportsProgrammaticRefund: boolean;
  readonly supportsPartialRefund: boolean;
}

export interface CreateCheckoutInput {
  orderId: string;
  orderNumber: string;
  userId: string;
  customerEmail: string;
  currency: 'VND' | 'USD';
  amountMinor: bigint;
  billingModel: 'FIXED_DURATION' | 'RECURRING';
  intervalMonths: 1 | 3 | 6 | 12;
  planCode: string;
  planName: string;
  successRedirectUrl: string;
  cancelRedirectUrl: string;
  idempotencyKey: string;
}

export interface CheckoutSessionResult {
  providerCheckoutRef: string;
  checkoutUrl: string | null;
  qrImageUrl?: string | null;
  paymentInstructions?: Record<string, string>;
  expiresAt: Date;
}

export interface VerifiedWebhookEvent {
  providerCode: ProviderCapabilities['providerCode'];
  providerEventId: string;
  eventType:
    | 'PAYMENT_SUCCEEDED'
    | 'PAYMENT_FAILED'
    | 'SUBSCRIPTION_RENEWED'
    | 'SUBSCRIPTION_RENEWAL_FAILED'
    | 'SUBSCRIPTION_CANCELLED'
    | 'PAYMENT_REFUNDED';
  orderNumber?: string;
  orderId?: string;
  providerTransactionId: string;
  providerSubscriptionRef?: string;
  currency: 'VND' | 'USD';
  amountMinor: bigint;
  occurredAt: Date;
  redactedPayload: Record<string, unknown>;
  rawPayloadSha256: string;
}

export interface IPaymentProviderAdapter {
  readonly capabilities: ProviderCapabilities;

  createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult>;
  createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult>;
  verifyWebhook(rawBody: Buffer, headers: Record<string, string | string[] | undefined>): Promise<VerifiedWebhookEvent>;
  retrievePayment(providerTransactionId: string): Promise<{
    status: 'PENDING' | 'PROCESSING' | 'SUCCEEDED' | 'FAILED' | 'REFUNDED' | 'CANCELLED';
    currency: 'VND' | 'USD';
    amountMinor: bigint;
  }>;
  refundPayment(input: {
    providerTransactionId: string;
    currency: 'VND' | 'USD';
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }): Promise<{ supported: boolean; providerRefundId: string | null; status: 'PENDING' | 'SUCCEEDED' | 'PENDING_MANUAL_SETTLEMENT' }>;
  cancelRecurringPayment(providerSubscriptionRef: string): Promise<{ cancelled: boolean }>;
  retrieveRecurringStatus(providerSubscriptionRef: string): Promise<{
    status: 'ACTIVE' | 'PAST_DUE' | 'CANCELLED' | 'UNSUPPORTED';
    currentPeriodEnd?: Date;
  }>;
}
```

### Capability Guard Enforcement
- Before `CheckoutService` creates an order with `billingModel === 'RECURRING'`, it checks `adapter.capabilities.supportsNativeRecurring`. If `false` (e.g., `VNPAY` or `SEPAY_VIETQR`), the backend immediately rejects with `422 PROVIDER_DOES_NOT_SUPPORT_RECURRING` rather than faking recurring renewals.
- If `refundPayment()` is called on a provider with `supportsProgrammaticRefund === false`, Billing records `payment_refunds.status = 'PENDING_MANUAL_SETTLEMENT'` and queues an audited Finance Admin settlement task instead of throwing an unhandled error.
