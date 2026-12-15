# Environment Variables Reference — AURA FX / APEX SNIPER SaaS

All backend configuration is read and validated at startup in `backend/src/config/env.ts` and `backend/src/security/crypto.ts`. Never commit `.env.local` or `.env.production` to Git.

## 1. Core Runtime & Networking
| Variable | Required | Default | Description |
|---|---|---|---|
| `NODE_ENV` | Yes (Prod) | `development` | `development`, `test`, `staging`, or `production`. Disables `SANDBOX_SIM` and enables `Secure` cookies when `production`. |
| `PORT` | No | `4000` | HTTP port bound by the API container. |
| `TRUST_PROXY` | Yes (Prod) | `0` | Set to `1` behind a single trusted TLS reverse proxy so client IPs and HTTPS scheme resolve accurately for rate-limiting. |
| `FRONTEND_ORIGINS` | Yes (Prod) | `http://localhost:5173,...` | Comma-separated allowlist of exact HTTPS Web SPA origins permitted for CORS credentials and CSRF `Origin` checks. |

## 2. PostgreSQL 16 & Redis Connections
| Variable | Required | Default | Description |
|---|---|---|---|
| `MIGRATION_DATABASE_URL` | Docker/CLI | — | PostgreSQL connection URL using `app_migrator` (schema owner). Used by `npm run db:migrate` (optional on Railway when auto-bootstrap is active). |
| `DATABASE_URL` | Yes | — | Runtime PostgreSQL connection URL (`app_login` in split-role mode, or `${{Postgres.DATABASE_URL}}` on Railway where startup bootstrap automatically switches the runtime pool to `app_login`). |
| `AUTO_BOOTSTRAP_DB` | No | Auto on Railway | Set to `true` to enable automatic 5-role RLS + migration + seed bootstrap on any cloud host (enabled automatically when `RAILWAY_ENVIRONMENT` or `BOOTSTRAP_DATABASE_URL` is present; set `false` to force-disable). |
| `BOOTSTRAP_DATABASE_URL` | Optional | — | Optional dedicated privileged PostgreSQL URL used strictly during startup role/migration bootstrap before closing and switching runtime traffic to `app_login`. |
| `APP_MIGRATOR_PASSWORD` / `APP_LOGIN_PASSWORD` | Optional | HMAC-derived | Optional explicit passwords assigned to `app_migrator` and `app_login` during cloud auto-bootstrap. |
| `DATABASE_SSL` / `DATABASE_CA_CERT` | Optional | — | Set `DATABASE_SSL=require` (and optional PEM/base64 `DATABASE_CA_CERT`) when connecting over external TLS proxies. |
| `INITIAL_SUPER_ADMIN_EMAIL` | Optional | — | If set, idempotently promotes the matching registered user email to `SUPER_ADMIN` during cloud bootstrap (audited in `audit_logs`; TOTP 2FA remains mandatory). |
| `DB_POOL_MAX` | No | `20` | Maximum concurrent PostgreSQL connections in the runtime pool. |
| `TEST_MIGRATION_DATABASE_URL` | Test only | Derived | Isolated test database migration URL used by Vitest suites. |
| `TEST_DATABASE_URL` | Test only | Derived | Isolated test database `app_login` URL used by Vitest suites. |
| `SKIP_LOCAL_PG16_AUTOSTART` | CI only | `0` | Set to `1` in Linux CI containers where PostgreSQL 16 runs as a service container instead of `.tools/pgsql16`. |
| `REDIS_URL` | Recommended | — | Authenticated Redis 7 connection string (`redis://:<password>@redis:6379/0`). |

## 3. Cryptographic Keys (Strict Key Separation)
| Variable | Required | Description |
|---|---|---|
| `JWT_KEY_ID` | Yes (Prod) | Key identifier (`kid`) embedded in Web (`aud=web-api`) and Agent (`aud=mt5-agent`) Ed25519 access JWTs. |
| `JWT_ED25519_PRIVATE_KEY_PEM` | Yes (Prod) | PKCS#8 PEM Ed25519 private key for minting short-lived access JWTs. |
| `JWT_ED25519_PUBLIC_KEY_PEM` | Yes (Prod) | SPKI PEM Ed25519 public key for verifying access JWTs. |
| `LEASE_KEY_ID` | Yes (Prod) | Key identifier (`kid`) for offline-verifiable Customer Agent Entitlement Leases. |
| `LEASE_ED25519_PRIVATE_KEY_PEM` | Yes (Prod) | Separate PKCS#8 PEM Ed25519 private key exclusively for signing Agent Entitlement Leases. |
| `LEASE_ED25519_PUBLIC_KEY_PEM` | Yes (Prod) | Separate SPKI PEM Ed25519 public key distributed to Windows Agents via `/api/v1/releases/latest`. |
| `TOTP_AES256_KEY_HEX` | Yes (Prod) | 64-character hexadecimal (32-byte / 256-bit) master key used for AES-256-GCM authenticated encryption of user TOTP 2FA secrets. |

## 4. OAuth & Payment Provider Secrets
| Variable | Market | Required When | Description |
|---|---|---|---|
| `GOOGLE_CLIENT_ID` | Global | Google OAuth active | Google Cloud Web Application OAuth 2.0 Client ID (PKCE `S256`). |
| `GOOGLE_CLIENT_SECRET` | Global | Confidential flow | Optional Google OAuth Client Secret. |
| `GOOGLE_REDIRECT_URI` | Global | Google OAuth active | Registered callback URI (`https://<domain>/auth/google-callback`). |
| `STRIPE_SECRET_KEY` | USD | Stripe enabled | Stripe API secret key (`sk_live_...` / `sk_test_...`). |
| `STRIPE_WEBHOOK_SECRET` | USD | Stripe enabled | Stripe webhook endpoint signing secret (`whsec_...`) for `Stripe-Signature` HMAC-SHA256 verification. |
| `PAYPAL_CLIENT_ID` / `PAYPAL_CLIENT_SECRET` | USD | PayPal enabled | PayPal REST API credentials and webhook verification keys. |
| `MOMO_PARTNER_CODE` / `MOMO_ACCESS_KEY` / `MOMO_SECRET_KEY` | VND | MoMo enabled | MoMo Business Merchant credentials & HMAC-SHA256 webhook secret. |
| `VNPAY_TMN_CODE` / `VNPAY_HASH_SECRET` | VND | VNPay enabled | VNPay Merchant terminal code & HMAC-SHA512 `vnp_SecureHash` secret. |
| `VNPAY_PAYMENT_URL` | VND | Optional | Defaults to `https://sandbox.vnpayment.vn/paymentv2/vpcpay.html` (override to `https://pay.vnpayment.vn/vpcpay.html` in production). |
| `SEPAY_BANK_CODE` / `SEPAY_BANK_ACCOUNT` / `SEPAY_WEBHOOK_SECRET` | VND | SePay VietQR enabled | Vietnamese bank transfer VietQR configuration and webhook HMAC/Bearer secret. |
| `SANDBOX_SIM_WEBHOOK_SECRET` | Dev/Test | Non-prod QA | HMAC secret for the `SANDBOX_SIM` local test adapter (automatically blocked in `NODE_ENV=production`). |

## 5. Agent Release Distribution
| Variable | Required | Default | Description |
|---|---|---|---|
| `MIN_SUPPORTED_AGENT_VERSION` | No | `3.0.0` | Minimum semantic version accepted by `/api/v1/agent/poll` before enforcing `426 AGENT_UPGRADE_REQUIRED`. |
| `INSTALLER_CDN_URL` | Optional | — | Verified `https://` URL for the Authenticode-signed Windows Agent `.exe` installer fallback when no DB release record overrides it. |
