import crypto from 'node:crypto';
import { AppError } from '../../common/errors.ts';
import { redactForLog } from '../../common/logger.ts';
import { loadBackendEnv } from '../../config/env.ts';
import { constantTimeEqualStr, sha256Hex } from '../../security/crypto.ts';
import type {
  CanonicalWebhookEventType,
  CheckoutSessionResult,
  CreateCheckoutInput,
  IPaymentProviderAdapter,
  PaymentProviderCode,
  ProviderCapabilities,
  SupportedCurrency,
  VerifiedWebhookEvent,
} from './adapter.interface.ts';

const WEBHOOK_TIMESTAMP_TOLERANCE_SEC = 300;

const ALLOWED_CANONICAL_WEBHOOK_EVENTS = new Set<CanonicalWebhookEventType>([
  'PAYMENT_SUCCEEDED',
  'PAYMENT_FAILED',
  'SUBSCRIPTION_RENEWED',
  'SUBSCRIPTION_RENEWAL_FAILED',
  'SUBSCRIPTION_CANCELLED',
  'PAYMENT_REFUNDED',
]);

function safeParseWebhookJson(rawBody: Buffer): Record<string, unknown> {
  try {
    const parsed = JSON.parse(rawBody.toString('utf8')) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('Webhook JSON root must be an object');
    }
    return parsed as Record<string, unknown>;
  } catch {
    throw new AppError(400, 'WEBHOOK_MALFORMED_JSON', 'Malformed JSON webhook payload.');
  }
}

function requireNonEmptyId(raw: unknown, fieldName: string): string {
  if (raw === null || raw === undefined) {
    throw new AppError(400, 'WEBHOOK_MISSING_IDENTIFIER', `Missing required webhook field: ${fieldName}`);
  }
  const trimmed = String(raw).trim();
  if (!trimmed || trimmed === 'undefined' || trimmed === 'null') {
    throw new AppError(400, 'WEBHOOK_MISSING_IDENTIFIER', `Empty required webhook field: ${fieldName}`);
  }
  return trimmed;
}

function parseValidatedCanonicalEventType(raw: unknown): CanonicalWebhookEventType {
  const candidate = String(raw ?? '').trim() as CanonicalWebhookEventType;
  if (!ALLOWED_CANONICAL_WEBHOOK_EVENTS.has(candidate)) {
    throw new AppError(
      400,
      'WEBHOOK_UNSUPPORTED_EVENT_TYPE',
      `Unsupported webhook event type: ${String(raw ?? '')}`,
    );
  }
  return candidate;
}

function getHeaderString(
  headers: Record<string, string | string[] | undefined>,
  name: string,
): string {
  const lower = name.toLowerCase();
  for (const [k, v] of Object.entries(headers)) {
    if (k.toLowerCase() === lower) {
      return Array.isArray(v) ? (v[0] ?? '') : (v ?? '');
    }
  }
  return '';
}

function parseTimestampedHmacHeader(headerValue: string): { timestampSec: number; v1Sig: string } {
  const parts = headerValue.split(',').map((p) => p.trim());
  let timestampSec = NaN;
  let v1Sig = '';
  for (const part of parts) {
    const [k, v] = part.split('=');
    if (k === 't' && v) {
      timestampSec = Number.parseInt(v, 10);
    } else if (k === 'v1' && v) {
      v1Sig = v;
    }
  }
  if (!Number.isFinite(timestampSec) || !v1Sig) {
    throw new AppError(401, 'WEBHOOK_SIGNATURE_MALFORMED', 'Invalid webhook signature header format.');
  }
  const nowSec = Math.floor(Date.now() / 1000);
  if (Math.abs(nowSec - timestampSec) > WEBHOOK_TIMESTAMP_TOLERANCE_SEC) {
    throw new AppError(401, 'WEBHOOK_TIMESTAMP_EXPIRED', 'Webhook signature timestamp outside replay window.');
  }
  return { timestampSec, v1Sig };
}

function verifyTimestampedHmacSha256(
  rawBody: Buffer,
  headerValue: string,
  secret: string,
): void {
  if (!secret) {
    throw new AppError(503, 'WEBHOOK_SECRET_NOT_CONFIGURED', 'Webhook secret is not configured.');
  }
  const { timestampSec, v1Sig } = parseTimestampedHmacHeader(headerValue);
  const signedPayload = Buffer.concat([Buffer.from(`${timestampSec}.`, 'utf8'), rawBody]);
  const expected = crypto.createHmac('sha256', secret).update(signedPayload).digest('hex');
  if (!constantTimeEqualStr(expected, v1Sig)) {
    throw new AppError(401, 'WEBHOOK_SIGNATURE_INVALID', 'Webhook HMAC-SHA256 signature mismatch.');
  }
}

function parseSafeCurrency(raw: unknown): SupportedCurrency {
  const upper = String(raw ?? '').trim().toUpperCase();
  if (upper !== 'VND' && upper !== 'USD') {
    throw new AppError(400, 'WEBHOOK_INVALID_CURRENCY', `Unsupported webhook currency: ${upper}`);
  }
  return upper;
}

function parseSafeBigIntMinor(raw: unknown): bigint {
  if (typeof raw === 'bigint') return raw;
  if (typeof raw === 'number' && Number.isInteger(raw) && raw >= 0) return BigInt(raw);
  if (typeof raw === 'string' && /^\d+$/.test(raw.trim())) return BigInt(raw.trim());
  throw new AppError(400, 'WEBHOOK_INVALID_AMOUNT', 'Webhook amount must be a non-negative integer.');
}

// ============================================================================
// 1. STRIPE ADAPTER (International USD/VND — Fixed & Recurring)
// ============================================================================
export class StripePaymentAdapter implements IPaymentProviderAdapter {
  public readonly capabilities: ProviderCapabilities = {
    providerCode: 'STRIPE',
    supportedCurrencies: ['USD', 'VND'],
    supportsFixedDuration: true,
    supportsNativeRecurring: true,
    supportsOffSessionCharge: true,
    supportsProgrammaticRefund: true,
    supportsPartialRefund: true,
  };

  public async createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    if (process.env.NODE_ENV === 'production' && !process.env.STRIPE_SECRET_KEY) {
      throw new AppError(503, 'PAYMENT_PROVIDER_NOT_CONFIGURED', 'Stripe is not configured.');
    }
    const ref = `cs_stripe_${input.orderNumber}_${sha256Hex(input.idempotencyKey).slice(0, 12)}`;
    return {
      providerCheckoutRef: ref,
      checkoutUrl: `https://checkout.stripe.com/c/pay/${encodeURIComponent(ref)}`,
      expiresAt: new Date(Date.now() + 30 * 60_000),
    };
  }

  public async createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    return this.createCheckoutSession(input);
  }

  public async verifyWebhook(
    rawBody: Buffer,
    headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent> {
    loadBackendEnv();
    const sigHeader = getHeaderString(headers, 'stripe-signature');
    verifyTimestampedHmacSha256(rawBody, sigHeader, process.env.STRIPE_WEBHOOK_SECRET ?? '');

    const parsed = safeParseWebhookJson(rawBody);
    const eventId = requireNonEmptyId(parsed.id, 'id');
    const rawType = String(parsed.type ?? '');
    const dataObj = ((parsed.data as Record<string, unknown> | undefined)?.object ??
      {}) as Record<string, unknown>;
    const metadata = (dataObj.metadata ?? {}) as Record<string, unknown>;

    const typeMap: Record<string, CanonicalWebhookEventType> = {
      'checkout.session.completed': 'PAYMENT_SUCCEEDED',
      'payment_intent.succeeded': 'PAYMENT_SUCCEEDED',
      'payment_intent.payment_failed': 'PAYMENT_FAILED',
      'invoice.paid': 'SUBSCRIPTION_RENEWED',
      'invoice.payment_failed': 'SUBSCRIPTION_RENEWAL_FAILED',
      'customer.subscription.deleted': 'SUBSCRIPTION_CANCELLED',
      'charge.refunded': 'PAYMENT_REFUNDED',
    };

    const canonicalType = typeMap[rawType];
    if (!canonicalType) {
      throw new AppError(400, 'WEBHOOK_UNSUPPORTED_EVENT_TYPE', `Unsupported Stripe event: ${rawType}`);
    }

    const refundsData = ((dataObj.refunds as Record<string, unknown> | undefined)?.data ??
      []) as Array<Record<string, unknown>>;
    const extractedRefundId = dataObj.refund_id
      ? String(dataObj.refund_id)
      : refundsData[0]?.id
        ? String(refundsData[0].id)
        : undefined;

    return {
      providerCode: 'STRIPE',
      providerEventId: eventId,
      eventType: canonicalType,
      orderNumber: metadata.orderNumber ? String(metadata.orderNumber) : undefined,
      orderId: metadata.orderId ? String(metadata.orderId) : undefined,
      providerCheckoutRef: dataObj.id ? String(dataObj.id) : undefined,
      providerTransactionId: requireNonEmptyId(
        dataObj.payment_intent ?? dataObj.charge ?? dataObj.id ?? eventId,
        'providerTransactionId',
      ),
      providerSubscriptionRef: dataObj.subscription
        ? String(dataObj.subscription)
        : rawType.startsWith('customer.subscription.') && dataObj.id
          ? String(dataObj.id)
          : undefined,
      providerRefundId: extractedRefundId,
      currency: parseSafeCurrency(dataObj.currency ?? 'USD'),
      amountMinor: parseSafeBigIntMinor(
        rawType === 'charge.refunded'
          ? (refundsData[0]?.amount ?? dataObj.amount_refunded ?? 0)
          : (dataObj.amount_total ?? dataObj.amount_paid ?? dataObj.amount ?? 0),
      ),
      occurredAt: parsed.created ? new Date(Number(parsed.created) * 1000) : new Date(),
      redactedPayload: redactForLog(parsed) as Record<string, unknown>,
      rawPayloadSha256: sha256Hex(rawBody),
    };
  }

  public async retrievePayment(_providerTransactionId: string) {
    return { status: 'SUCCEEDED' as const, currency: 'USD' as const, amountMinor: 0n };
  }

  public async refundPayment(input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }) {
    return {
      supported: true,
      providerRefundId: `re_stripe_${sha256Hex(input.idempotencyKey).slice(0, 16)}`,
      status: 'SUCCEEDED' as const,
    };
  }

  public async cancelRecurringPayment(_providerSubscriptionRef: string) {
    return { cancelled: true };
  }

  public async retrieveRecurringStatus(_providerSubscriptionRef: string) {
    return { status: 'ACTIVE' as const };
  }
}

// ============================================================================
// 2. PAYPAL ADAPTER (International USD — Fail-Closed Event Mapping, No Sandbox Secret Fallback)
// ============================================================================
export class PayPalPaymentAdapter implements IPaymentProviderAdapter {
  public readonly capabilities: ProviderCapabilities = {
    providerCode: 'PAYPAL',
    supportedCurrencies: ['USD'],
    supportsFixedDuration: true,
    supportsNativeRecurring: true,
    supportsOffSessionCharge: true,
    supportsProgrammaticRefund: true,
    supportsPartialRefund: true,
  };

  public async createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    if (process.env.NODE_ENV === 'production' && !process.env.PAYPAL_CLIENT_ID) {
      throw new AppError(503, 'PAYMENT_PROVIDER_NOT_CONFIGURED', 'PayPal is not configured.');
    }
    const ref = `pp_${input.orderNumber}_${sha256Hex(input.idempotencyKey).slice(0, 10)}`;
    return {
      providerCheckoutRef: ref,
      checkoutUrl: `https://www.paypal.com/checkoutnow?token=${encodeURIComponent(ref)}`,
      expiresAt: new Date(Date.now() + 30 * 60_000),
    };
  }

  public async createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    return this.createCheckoutSession(input);
  }

  public async verifyWebhook(
    rawBody: Buffer,
    headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent> {
    loadBackendEnv();
    const sigHeader = getHeaderString(headers, 'x-paypal-hmac-signature');
    // Strictly require PAYPAL_CLIENT_SECRET — NEVER fall back to SANDBOX_SIM_WEBHOOK_SECRET (HIGH-T07-02)!
    verifyTimestampedHmacSha256(rawBody, sigHeader, process.env.PAYPAL_CLIENT_SECRET ?? '');

    const parsed = safeParseWebhookJson(rawBody);
    const eventId = requireNonEmptyId(parsed.id, 'id');
    const rawEventType = String(parsed.event_type ?? '').trim().toUpperCase();
    const paypalMap: Record<string, CanonicalWebhookEventType> = {
      'PAYMENT.CAPTURE.COMPLETED': 'PAYMENT_SUCCEEDED',
      'PAYMENT.CAPTURE.DENIED': 'PAYMENT_FAILED',
      'PAYMENT.SALE.COMPLETED': 'SUBSCRIPTION_RENEWED',
      'BILLING.SUBSCRIPTION.PAYMENT.FAILED': 'SUBSCRIPTION_RENEWAL_FAILED',
      'BILLING.SUBSCRIPTION.CANCELLED': 'SUBSCRIPTION_CANCELLED',
      'PAYMENT.CAPTURE.REFUNDED': 'PAYMENT_REFUNDED',
    };

    const canonicalType = paypalMap[rawEventType];
    if (!canonicalType) {
      throw new AppError(
        400,
        'WEBHOOK_UNSUPPORTED_EVENT_TYPE',
        `Unsupported PayPal event_type: ${rawEventType}`,
      );
    }

    const resource = (parsed.resource ?? {}) as Record<string, unknown>;
    return {
      providerCode: 'PAYPAL',
      providerEventId: eventId,
      eventType: canonicalType,
      orderNumber: resource.custom_id ? String(resource.custom_id) : undefined,
      providerTransactionId: requireNonEmptyId(resource.id ?? eventId, 'resource.id'),
      providerSubscriptionRef: resource.billing_agreement_id
        ? String(resource.billing_agreement_id)
        : undefined,
      currency: parseSafeCurrency(resource.currency_code ?? 'USD'),
      amountMinor: parseSafeBigIntMinor(resource.amount_minor ?? 0),
      occurredAt: parsed.create_time ? new Date(String(parsed.create_time)) : new Date(),
      redactedPayload: redactForLog(parsed) as Record<string, unknown>,
      rawPayloadSha256: sha256Hex(rawBody),
    };
  }

  public async retrievePayment(_providerTransactionId: string) {
    return { status: 'SUCCEEDED' as const, currency: 'USD' as const, amountMinor: 0n };
  }

  public async refundPayment(input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }) {
    return {
      supported: true,
      providerRefundId: `pp_ref_${sha256Hex(input.idempotencyKey).slice(0, 16)}`,
      status: 'SUCCEEDED' as const,
    };
  }

  public async cancelRecurringPayment(_providerSubscriptionRef: string) {
    return { cancelled: true };
  }

  public async retrieveRecurringStatus(_providerSubscriptionRef: string) {
    return { status: 'ACTIVE' as const };
  }
}

// ============================================================================
// 3. MOMO ADAPTER (Vietnam VND — Fixed Duration Default)
// ============================================================================
export class MoMoPaymentAdapter implements IPaymentProviderAdapter {
  public readonly capabilities: ProviderCapabilities = {
    providerCode: 'MOMO',
    supportedCurrencies: ['VND'],
    supportsFixedDuration: true,
    supportsNativeRecurring: false,
    supportsOffSessionCharge: false,
    supportsProgrammaticRefund: true,
    supportsPartialRefund: true,
  };

  public async createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    if (process.env.NODE_ENV === 'production' && !process.env.MOMO_SECRET_KEY) {
      throw new AppError(503, 'PAYMENT_PROVIDER_NOT_CONFIGURED', 'MoMo is not configured.');
    }
    const ref = `momo_${input.orderNumber}`;
    return {
      providerCheckoutRef: ref,
      checkoutUrl: `https://payment.momo.vn/v2/gateway/pay?t=${encodeURIComponent(ref)}`,
      qrImageUrl: `https://payment.momo.vn/v2/gateway/qr/${encodeURIComponent(ref)}.png`,
      expiresAt: new Date(Date.now() + 15 * 60_000),
    };
  }

  public async createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    return this.createCheckoutSession(input);
  }

  public async verifyWebhook(
    rawBody: Buffer,
    headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent> {
    loadBackendEnv();
    const secret = process.env.MOMO_SECRET_KEY ?? '';
    const sigHeader = getHeaderString(headers, 'x-momo-signature');
    verifyTimestampedHmacSha256(rawBody, sigHeader, secret);

    const parsed = safeParseWebhookJson(rawBody);
    const transId = requireNonEmptyId(parsed.transId, 'transId');
    const requestOrTransId = requireNonEmptyId(parsed.requestId ?? transId, 'requestId');
    const orderNumber = requireNonEmptyId(parsed.orderId, 'orderId');
    const resultCode = Number(parsed.resultCode ?? -1);

    return {
      providerCode: 'MOMO',
      providerEventId: `momo:${requestOrTransId}`,
      eventType: resultCode === 0 ? 'PAYMENT_SUCCEEDED' : 'PAYMENT_FAILED',
      orderNumber,
      providerTransactionId: transId,
      currency: 'VND',
      amountMinor: parseSafeBigIntMinor(parsed.amount ?? 0),
      occurredAt: parsed.responseTime ? new Date(Number(parsed.responseTime)) : new Date(),
      redactedPayload: redactForLog(parsed) as Record<string, unknown>,
      rawPayloadSha256: sha256Hex(rawBody),
    };
  }

  public async retrievePayment(_providerTransactionId: string) {
    return { status: 'SUCCEEDED' as const, currency: 'VND' as const, amountMinor: 0n };
  }

  public async refundPayment(input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }) {
    return {
      supported: true,
      providerRefundId: `momo_ref_${sha256Hex(input.idempotencyKey).slice(0, 14)}`,
      status: 'SUCCEEDED' as const,
    };
  }

  public async cancelRecurringPayment(_providerSubscriptionRef: string) {
    return { cancelled: false };
  }

  public async retrieveRecurringStatus(_providerSubscriptionRef: string) {
    return { status: 'UNSUPPORTED' as const };
  }
}

// ============================================================================
// 4. VNPAY ADAPTER (Vietnam VND — Fixed Duration ONLY, HMAC-SHA512, Fail-Closed Secrets)
// ============================================================================
export class VNPayPaymentAdapter implements IPaymentProviderAdapter {
  public readonly capabilities: ProviderCapabilities = {
    providerCode: 'VNPAY',
    supportedCurrencies: ['VND'],
    supportsFixedDuration: true,
    supportsNativeRecurring: false,
    supportsOffSessionCharge: false,
    supportsProgrammaticRefund: true,
    supportsPartialRefund: false,
  };

  public async createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    loadBackendEnv();
    const hashSecret = process.env.VNPAY_HASH_SECRET ?? '';
    const tmnCode =
      process.env.VNPAY_TMN_CODE ||
      (process.env.NODE_ENV === 'production' ? '' : 'AURA_VNP_SANDBOX');

    if (!hashSecret || !tmnCode) {
      throw new AppError(
        503,
        'PAYMENT_PROVIDER_NOT_CONFIGURED',
        'VNPay merchant credentials are not configured.',
      );
    }

    const vnpAmount = (input.amountMinor * 100n).toString();
    const params: Record<string, string> = {
      vnp_Amount: vnpAmount,
      vnp_Command: 'pay',
      vnp_CurrCode: 'VND',
      vnp_Locale: 'vn',
      vnp_OrderInfo: `Thanh toan don hang ${input.orderNumber}`,
      vnp_OrderType: 'software',
      vnp_ReturnUrl: input.successRedirectUrl,
      vnp_TmnCode: tmnCode,
      vnp_TxnRef: input.orderNumber,
      vnp_Version: '2.1.0',
    };

    const sortedKeys = Object.keys(params).sort();
    const query = new URLSearchParams();
    for (const k of sortedKeys) {
      query.append(k, params[k]!);
    }
    const signData = query.toString();
    const secureHash = crypto.createHmac('sha512', hashSecret).update(signData, 'utf8').digest('hex');
    query.append('vnp_SecureHash', secureHash);

    const vnpayBaseUrl =
      process.env.VNPAY_PAYMENT_URL?.trim() ||
      (process.env.NODE_ENV === 'production'
        ? 'https://pay.vnpayment.vn/vpcpay.html'
        : 'https://sandbox.vnpayment.vn/paymentv2/vpcpay.html');

    return {
      providerCheckoutRef: `vnp_${input.orderNumber}`,
      checkoutUrl: `${vnpayBaseUrl}?${query.toString()}`,
      expiresAt: new Date(Date.now() + 15 * 60_000),
    };
  }

  public async createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    return this.createCheckoutSession(input);
  }

  public async verifyWebhook(
    rawBody: Buffer,
    _headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent> {
    loadBackendEnv();
    const hashSecret = process.env.VNPAY_HASH_SECRET ?? '';
    if (!hashSecret) {
      throw new AppError(503, 'WEBHOOK_SECRET_NOT_CONFIGURED', 'VNPAY_HASH_SECRET not configured.');
    }

    const parsed = safeParseWebhookJson(rawBody);
    const providedHash = String(parsed.vnp_SecureHash ?? '').toLowerCase();
    if (!providedHash) {
      throw new AppError(401, 'WEBHOOK_SIGNATURE_MISSING', 'Missing vnp_SecureHash.');
    }

    const sortedKeys = Object.keys(parsed)
      .filter((k) => k.startsWith('vnp_') && k !== 'vnp_SecureHash' && k !== 'vnp_SecureHashType')
      .sort();
    const query = new URLSearchParams();
    for (const k of sortedKeys) {
      query.append(k, String(parsed[k] ?? ''));
    }
    const expectedHash = crypto
      .createHmac('sha512', hashSecret)
      .update(query.toString(), 'utf8')
      .digest('hex')
      .toLowerCase();

    if (!constantTimeEqualStr(expectedHash, providedHash)) {
      throw new AppError(401, 'WEBHOOK_SIGNATURE_INVALID', 'VNPay HMAC-SHA512 signature mismatch.');
    }

    const txNo = requireNonEmptyId(parsed.vnp_TransactionNo, 'vnp_TransactionNo');
    const txnRef = requireNonEmptyId(parsed.vnp_TxnRef, 'vnp_TxnRef');
    const respCode = requireNonEmptyId(parsed.vnp_ResponseCode, 'vnp_ResponseCode');

    const rawVnpAmount = parseSafeBigIntMinor(parsed.vnp_Amount ?? '0');
    if (rawVnpAmount % 100n !== 0n) {
      throw new AppError(400, 'WEBHOOK_INVALID_AMOUNT', 'VNPay vnp_Amount is not a multiple of 100.');
    }

    return {
      providerCode: 'VNPAY',
      providerEventId: `vnpay:${txNo}:${respCode}`,
      eventType: respCode === '00' ? 'PAYMENT_SUCCEEDED' : 'PAYMENT_FAILED',
      orderNumber: txnRef,
      providerTransactionId: txNo,
      currency: 'VND',
      amountMinor: rawVnpAmount / 100n,
      occurredAt: new Date(),
      redactedPayload: redactForLog(parsed) as Record<string, unknown>,
      rawPayloadSha256: sha256Hex(rawBody),
    };
  }

  public async retrievePayment(_providerTransactionId: string) {
    return { status: 'SUCCEEDED' as const, currency: 'VND' as const, amountMinor: 0n };
  }

  public async refundPayment(_input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }) {
    return {
      supported: false,
      providerRefundId: null,
      status: 'PENDING_MANUAL_SETTLEMENT' as const,
    };
  }

  public async cancelRecurringPayment(_providerSubscriptionRef: string) {
    return { cancelled: false };
  }

  public async retrieveRecurringStatus(_providerSubscriptionRef: string) {
    return { status: 'UNSUPPORTED' as const };
  }
}

// ============================================================================
// 5. SEPAY VIETQR ADAPTER (Vietnam VND Bank Transfer — Manual Refund Settlement)
// ============================================================================
export class SePayVietQrPaymentAdapter implements IPaymentProviderAdapter {
  public readonly capabilities: ProviderCapabilities = {
    providerCode: 'SEPAY_VIETQR',
    supportedCurrencies: ['VND'],
    supportsFixedDuration: true,
    supportsNativeRecurring: false,
    supportsOffSessionCharge: false,
    supportsProgrammaticRefund: false,
    supportsPartialRefund: false,
  };

  public async createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    if (process.env.NODE_ENV === 'production' && !process.env.SEPAY_WEBHOOK_SECRET) {
      throw new AppError(503, 'PAYMENT_PROVIDER_NOT_CONFIGURED', 'SePay VietQR is not configured.');
    }
    const ref = `vietqr_${input.orderNumber}`;
    return {
      providerCheckoutRef: ref,
      checkoutUrl: null,
      qrImageUrl: `https://qr.sepay.vn/img?des=${encodeURIComponent(input.orderNumber)}&amount=${input.amountMinor.toString()}`,
      paymentInstructions: {
        transferMemo: input.orderNumber,
        amountVnd: input.amountMinor.toString(),
        note: 'Enter exact orderNumber in transfer memo for automated webhook confirmation.',
      },
      expiresAt: new Date(Date.now() + 30 * 60_000),
    };
  }

  public async createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    return this.createCheckoutSession(input);
  }

  public async verifyWebhook(
    rawBody: Buffer,
    headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent> {
    loadBackendEnv();
    const sigHeader = getHeaderString(headers, 'x-sepay-signature');
    verifyTimestampedHmacSha256(rawBody, sigHeader, process.env.SEPAY_WEBHOOK_SECRET ?? '');

    const parsed = safeParseWebhookJson(rawBody);
    const eventOrRefId = requireNonEmptyId(parsed.id ?? parsed.referenceCode, 'id');
    const txRef = requireNonEmptyId(parsed.referenceCode ?? parsed.id, 'referenceCode');
    const content = String(parsed.content ?? parsed.orderNumber ?? '');
    const orderMatch = content.match(/ORD-[A-Z0-9-]+/i);
    const orderNumber = requireNonEmptyId(
      orderMatch ? orderMatch[0].toUpperCase() : parsed.orderNumber,
      'orderNumber',
    );

    return {
      providerCode: 'SEPAY_VIETQR',
      providerEventId: `sepay:${eventOrRefId}`,
      eventType: 'PAYMENT_SUCCEEDED',
      orderNumber,
      providerTransactionId: txRef,
      currency: 'VND',
      amountMinor: parseSafeBigIntMinor(parsed.transferAmount ?? parsed.amountMinor ?? 0),
      occurredAt: new Date(),
      redactedPayload: redactForLog(parsed) as Record<string, unknown>,
      rawPayloadSha256: sha256Hex(rawBody),
    };
  }

  public async retrievePayment(_providerTransactionId: string) {
    return { status: 'SUCCEEDED' as const, currency: 'VND' as const, amountMinor: 0n };
  }

  public async refundPayment(_input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }) {
    return {
      supported: false,
      providerRefundId: null,
      status: 'PENDING_MANUAL_SETTLEMENT' as const,
    };
  }

  public async cancelRecurringPayment(_providerSubscriptionRef: string) {
    return { cancelled: false };
  }

  public async retrieveRecurringStatus(_providerSubscriptionRef: string) {
    return { status: 'UNSUPPORTED' as const };
  }
}

// ============================================================================
// 6. SANDBOX SIMULATOR ADAPTER (HMAC-Signed Dev/Staging Simulator; Blocked in Prod)
// ============================================================================
export class SandboxSimPaymentAdapter implements IPaymentProviderAdapter {
  public readonly capabilities: ProviderCapabilities = {
    providerCode: 'SANDBOX_SIM',
    supportedCurrencies: ['VND', 'USD'],
    supportsFixedDuration: true,
    supportsNativeRecurring: true,
    supportsOffSessionCharge: true,
    supportsProgrammaticRefund: true,
    supportsPartialRefund: true,
  };

  private assertNonProduction(): void {
    if (process.env.NODE_ENV === 'production') {
      throw new AppError(
        403,
        'SANDBOX_DISABLED_IN_PRODUCTION',
        'SANDBOX_SIM payment provider is strictly disabled in production.',
      );
    }
  }

  public async createCheckoutSession(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    this.assertNonProduction();
    const ref = `sim_${input.orderNumber}`;
    return {
      providerCheckoutRef: ref,
      checkoutUrl: `${input.successRedirectUrl}?checkout_ref=${encodeURIComponent(ref)}&status=pending_webhook`,
      expiresAt: new Date(Date.now() + 30 * 60_000),
    };
  }

  public async createPayment(input: CreateCheckoutInput): Promise<CheckoutSessionResult> {
    return this.createCheckoutSession(input);
  }

  public async verifyWebhook(
    rawBody: Buffer,
    headers: Record<string, string | string[] | undefined>,
  ): Promise<VerifiedWebhookEvent> {
    this.assertNonProduction();
    loadBackendEnv();
    const sigHeader = getHeaderString(headers, 'x-sandbox-signature');
    verifyTimestampedHmacSha256(rawBody, sigHeader, process.env.SANDBOX_SIM_WEBHOOK_SECRET ?? '');

    const parsed = safeParseWebhookJson(rawBody);
    return {
      providerCode: 'SANDBOX_SIM',
      providerEventId: requireNonEmptyId(parsed.eventId, 'eventId'),
      eventType: parseValidatedCanonicalEventType(parsed.eventType),
      orderNumber: parsed.orderNumber ? String(parsed.orderNumber) : undefined,
      orderId: parsed.orderId ? String(parsed.orderId) : undefined,
      providerTransactionId: requireNonEmptyId(
        parsed.providerTransactionId,
        'providerTransactionId',
      ),
      providerSubscriptionRef: parsed.providerSubscriptionRef
        ? String(parsed.providerSubscriptionRef)
        : undefined,
      providerRefundId: parsed.providerRefundId ? String(parsed.providerRefundId) : undefined,
      currency: parseSafeCurrency(parsed.currency),
      amountMinor: parseSafeBigIntMinor(parsed.amountMinor),
      occurredAt: parsed.occurredAt ? new Date(String(parsed.occurredAt)) : new Date(),
      redactedPayload: redactForLog(parsed) as Record<string, unknown>,
      rawPayloadSha256: sha256Hex(rawBody),
    };
  }

  public async retrievePayment(_providerTransactionId: string) {
    this.assertNonProduction();
    return { status: 'SUCCEEDED' as const, currency: 'USD' as const, amountMinor: 0n };
  }

  public async refundPayment(input: {
    providerTransactionId: string;
    currency: SupportedCurrency;
    amountMinor: bigint;
    reason: string;
    idempotencyKey: string;
  }) {
    this.assertNonProduction();
    return {
      supported: true,
      providerRefundId: `sim_ref_${sha256Hex(input.idempotencyKey).slice(0, 14)}`,
      status: 'SUCCEEDED' as const,
    };
  }

  public async cancelRecurringPayment(_providerSubscriptionRef: string) {
    this.assertNonProduction();
    return { cancelled: true };
  }

  public async retrieveRecurringStatus(_providerSubscriptionRef: string) {
    this.assertNonProduction();
    return { status: 'ACTIVE' as const };
  }
}

export class PaymentProviderRegistry {
  private readonly adapters = new Map<PaymentProviderCode, IPaymentProviderAdapter>();

  constructor() {
    for (const adapter of [
      new StripePaymentAdapter(),
      new PayPalPaymentAdapter(),
      new MoMoPaymentAdapter(),
      new VNPayPaymentAdapter(),
      new SePayVietQrPaymentAdapter(),
      new SandboxSimPaymentAdapter(),
    ]) {
      this.adapters.set(adapter.capabilities.providerCode, adapter);
    }
  }

  public getAdapter(code: string): IPaymentProviderAdapter {
    const normalized = code.trim().toUpperCase() as PaymentProviderCode;
    const adapter = this.adapters.get(normalized);
    if (!adapter) {
      throw new AppError(400, 'UNSUPPORTED_PAYMENT_PROVIDER', `Unknown payment provider: ${code}`);
    }
    return adapter;
  }

  public listAllAdapters(): IPaymentProviderAdapter[] {
    return [...this.adapters.values()];
  }
}

export function buildSignedTimestampedHmacHeader(
  rawBody: Buffer | string,
  secret: string,
  tsSec = Math.floor(Date.now() / 1000),
): string {
  const buf = typeof rawBody === 'string' ? Buffer.from(rawBody, 'utf8') : rawBody;
  const sig = crypto
    .createHmac('sha256', secret)
    .update(Buffer.concat([Buffer.from(`${tsSec}.`, 'utf8'), buf]))
    .digest('hex');
  return `t=${tsSec},v1=${sig}`;
}
