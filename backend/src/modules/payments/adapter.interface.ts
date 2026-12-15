export type PaymentProviderCode =
  | 'STRIPE'
  | 'PAYPAL'
  | 'MOMO'
  | 'VNPAY'
  | 'SEPAY_VIETQR'
  | 'SANDBOX_SIM';

export type SupportedCurrency = 'VND' | 'USD';

export interface ProviderCapabilities {
  readonly providerCode: PaymentProviderCode;
  readonly supportedCurrencies: ReadonlyArray<SupportedCurrency>;
  readonly supportsFixedDuration: boolean;
  readonly supportsNativeRecurring: boolean;
  readonly supportsOffSessionCharge: boolean;
  readonly supportsProgrammaticRefund: boolean;
  readonly supportsPartialRefund: boolean;
}

export interface CreateCheckoutInput {
  orderId: string;
  orderNumber: string;
  userId: string;
  customerEmail: string;
  currency: SupportedCurrency;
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

export type CanonicalWebhookEventType =
  | 'PAYMENT_SUCCEEDED'
  | 'PAYMENT_FAILED'
  | 'SUBSCRIPTION_RENEWED'
  | 'SUBSCRIPTION_RENEWAL_FAILED'
  | 'SUBSCRIPTION_CANCELLED'
  | 'PAYMENT_REFUNDED';

export interface VerifiedWebhookEvent {
  providerCode: PaymentProviderCode;
  providerEventId: string;
  eventType: CanonicalWebhookEventType;
  orderNumber?: string;
  orderId?: string;
  providerCheckoutRef?: string;
  providerTransactionId: string;
  providerSubscriptionRef?: string;
  providerRefundId?: string;
  currency: SupportedCurrency;
  amountMinor: bigint;
  occurredAt: Date;
  redactedPayload: Record<string, unknown>;
  rawPayloadSha256: string;
}

export interface IPaymentProviderAdapter {
  readonly capabilities: ProviderCapabilities;

  createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult>;
  createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult>;
  verifyWebhook(
    rawBody: Buffer,
    headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent>;
  retrievePayment(providerTransactionId: string): Promise<{
    status: 'PENDING' | 'PROCESSING' | 'SUCCEEDED' | 'FAILED' | 'REFUNDED' | 'CANCELLED';
    currency: SupportedCurrency;
    amountMinor: bigint;
  }>;
  refundPayment(input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }): Promise<{
    supported: boolean;
    providerRefundId: string | null;
    status: 'PENDING' | 'SUCCEEDED' | 'PENDING_MANUAL_SETTLEMENT';
  }>;
  cancelRecurringPayment(providerSubscriptionRef: string): Promise<{ cancelled: boolean }>;
  retrieveRecurringStatus(providerSubscriptionRef: string): Promise<{
    status: 'ACTIVE' | 'PAST_DUE' | 'CANCELLED' | 'UNSUPPORTED';
    currentPeriodEnd?: Date;
  }>;
}
