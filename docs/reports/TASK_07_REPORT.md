# TASK 07 REPORT — PAYMENT PROVIDER ADAPTERS & WEBHOOK SECURITY (`TASK_07_REPORT.md` — Rev 2)

- **Objective**: Implement the provider-independent `IPaymentProviderAdapter` layer (`STRIPE`, `PAYPAL`, `MOMO`, `VNPAY`, `SEPAY_VIETQR`, and dev/staging `SANDBOX_SIM`), raw-body cryptographic webhook verification, retry-safe `(provider_code, provider_event_id)` inbox idempotency, amount/currency mismatch quarantine (`QUARANTINED_MISMATCH`), out-of-order stale-event protection (`IGNORED_STALE`), off-session `RECURRING_RENEWAL` settlement, immutable `invoices` issuance, and audited refunds (`SUCCEEDED` & `PENDING_MANUAL_SETTLEMENT`).
- **Files Inspected**: `docs/architecture/PAYMENT_PROVIDER_ADAPTER.md`, `docs/architecture/BILLING_ARCHITECTURE.md`, `backend/src/db/migrations/0001_initial_foundation.sql`.
- **Files Created**:
  - `backend/src/modules/payments/{adapter.interface,adapters}.ts`
  - `docs/reports/TASK_07_REPORT.md`
- **Files Modified**: `backend/src/modules/billing/{billing.service,billing.routes}.ts`, `backend/src/app.ts`, `backend/tests/billing_payments.test.ts`, `docs/project/PROGRESS.md`.
- **Rev 2 Security Remediations Verified**:
  - **`[HIGH-T07-01]`**:
    1. **Webhook Retry Recovery**: `payment_webhook_events` rows in terminal states (`SUCCEEDED`, `IGNORED_DUPLICATE`, `IGNORED_STALE`, `QUARANTINED_MISMATCH`) short-circuit as duplicates, whereas rows in `FAILED` (or interrupted `PROCESSING`) are locked `FOR UPDATE`, reset to `PROCESSING`, and cleanly re-executed on gateway retry.
    2. **Cycle-1 Stripe Double-Credit Prevention**: `handleOffSessionRecurringRenewal` deduplicates any `invoice.paid` (`SUBSCRIPTION_RENEWED`) event whose `providerTransactionId` (`payment_intent`) already exists in `payment_transactions` from `checkout.session.completed` (`IGNORED_DUPLICATE`, zero double-extension or double affiliate credit).
    3. **Subscription State Guard**: `handleOffSessionRecurringRenewal` enforces `sub.billing_model === 'RECURRING' && sub.auto_renew_authorized && (sub.status === 'ACTIVE' || sub.status === 'PAST_DUE')`, marking late/rogue renewals on `PENDING`, `CANCELLED`, `SUSPENDED`, `SUPERSEDED`, or `REFUNDED` mandates as `IGNORED_STALE`.
    4. **Refund Webhook Validation**: `handleWebhookRefunded` verifies transaction state, currency, and `0 < amountMinor <= originalAmount`, quarantining invalid refund webhooks as `QUARANTINED_MISMATCH`.
  - **`[HIGH-T07-02]`**:
    1. **PayPal Fail-Closed Mapping & Dedicated Secret**: Removed `SANDBOX_SIM_WEBHOOK_SECRET` fallback from `PayPalPaymentAdapter` (`503 WEBHOOK_SECRET_NOT_CONFIGURED` if `PAYPAL_CLIENT_SECRET` is unset) and replaced permissive default event mapping with an explicit allowlist (`PAYMENT.CAPTURE.COMPLETED`, `PAYMENT.CAPTURE.DENIED`, `PAYMENT.SALE.COMPLETED`, `BILLING.SUBSCRIPTION.PAYMENT.FAILED`, `BILLING.SUBSCRIPTION.CANCELLED`, `PAYMENT.CAPTURE.REFUNDED`), rejecting unknown events with `400 WEBHOOK_UNSUPPORTED_EVENT_TYPE`.
    2. **Adapter Hardening**: Added `safeParseWebhookJson()` (`400 WEBHOOK_MALFORMED_JSON`), `requireNonEmptyId()` (`400 WEBHOOK_MISSING_IDENTIFIER`), `parseValidatedCanonicalEventType()` in `SANDBOX_SIM`, exact `% 100n === 0n` check on VNPay `vnp_Amount`, and fail-closed `VNPAY_TMN_CODE` in production.
- **Tests Executed & Results**: `14 / 14` integration tests passing in `backend/tests/billing_payments.test.ts` (`42 / 42` cumulative across all suites) on real PostgreSQL 16.6 TCP (`mt5_saas_test`).
- **Known Issues / Remaining Risks**: Live merchant sandbox/production API calls require merchant account credentials (`STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `PAYPAL_*`, `MOMO_*`, `VNPAY_*`, `SEPAY_WEBHOOK_SECRET`) provisioned by the business owner (`TASK 14` owner checklist).
- **Manual Actions Required**: Complete merchant onboarding and configure live webhook URLs (`/api/v1/payments/webhook/{stripe|paypal|momo|vnpay|sepay_vietqr}`) in each payment gateway dashboard before production launch.
- **Recommended Next Task**: `TASK 08 — License & Device Management`.
