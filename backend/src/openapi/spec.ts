export function buildOpenApi31Spec() {
  return {
    openapi: '3.1.0',
    info: {
      title: 'AURA FX / APEX SNIPER — Multi-Tenant MT5 Automated Trading SaaS API',
      version: '1.0.0',
      description:
        'Production versioned REST API (/api/v1) for Customer-Side MT5 Automated Trading SaaS: Argon2id + TOTP 2FA Authentication, Dual-Currency (VND/USD) Billing & Webhook Settlement, Non-Withdrawable 15% Affiliate Time-Extension Ledger, Ed25519 Signed Entitlement Leases, Zero-Password MT5 Account Registry, 11-State Execution Jobs, and Phase 8 Audited Admin Control Plane.',
    },
    servers: [
      { url: 'http://localhost:4000', description: 'Local Development Server' },
      { url: 'https://api.aurafx.io', description: 'Production HTTPS API Gateway' },
    ],
    components: {
      securitySchemes: {
        WebBearerJwt: {
          type: 'http',
          scheme: 'bearer',
          bearerFormat: 'EdDSA JWT (aud=web-api)',
        },
        AgentSignedAuth: {
          type: 'http',
          scheme: 'bearer',
          bearerFormat:
            'EdDSA JWT (aud=mt5-agent) + X-Device-Id + X-Timestamp (±60s) + X-Nonce + X-Signature-Ed25519 over METHOD\\nPATH_WITH_QUERY\\nX-Device-Id\\nX-Timestamp\\nX-Nonce\\nSHA256_HEX(RAW_BODY)',
        },
        CommodityAgentSignedAuth: {
          type: 'http',
          scheme: 'bearer',
          bearerFormat:
            'EdDSA JWT (aud=commodity-agent) + X-Device-Id + X-Timestamp (±60s) + X-Nonce + X-Signature-Ed25519',
        },
      },
    },
    paths: {
      '/health/live': {
        get: { summary: 'Liveness probe', tags: ['Health'], responses: { '200': { description: 'Process live' } } },
      },
      '/health/ready': {
        get: { summary: 'Readiness probe (PostgreSQL 16 connectivity)', tags: ['Health'], responses: { '200': { description: 'Database connected' } } },
      },
      '/api/v1/auth/register': {
        post: { summary: 'Register customer account (Argon2id + Risk Disclosure)', tags: ['Auth'], responses: { '201': { description: 'Pending email verification' } } },
      },
      '/api/v1/auth/verify-email': {
        post: { summary: 'Verify account email token', tags: ['Auth'], responses: { '200': { description: 'Account activated' } } },
      },
      '/api/v1/auth/login': {
        post: { summary: 'Authenticate with Argon2id + optional RFC 6238 TOTP 2FA', tags: ['Auth'], responses: { '200': { description: 'Session issued' }, '401': { description: 'Invalid credentials or MFA_TOTP_REQUIRED' }, '423': { description: 'Account locked' } } },
      },
      '/api/v1/auth/refresh': {
        post: { summary: 'Rotate single-use refresh token (HttpOnly cookie + X-CSRF-Token or Desktop body)', tags: ['Auth'], responses: { '200': { description: 'Rotated session tokens' } } },
      },
      '/api/v1/auth/logout': {
        post: { summary: 'Revoke active session', tags: ['Auth'], responses: { '200': { description: 'Logged out' } } },
      },
      '/api/v1/auth/forgot-password': {
        post: { summary: 'Request password recovery token', tags: ['Auth'], responses: { '200': { description: 'Accepted' } } },
      },
      '/api/v1/auth/reset-password': {
        post: { summary: 'Reset password and revoke existing sessions', tags: ['Auth'], responses: { '200': { description: 'Password updated' } } },
      },
      '/api/v1/auth/mfa/totp/setup': {
        post: { summary: 'Initialize AES-256-GCM encrypted TOTP 2FA secret', tags: ['Auth'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Base32 secret & otpauth URI' } } },
      },
      '/api/v1/auth/mfa/totp/enable': {
        post: { summary: 'Verify 6-digit TOTP and enable 2FA', tags: ['Auth'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: '2FA enabled & MFA-verified JWT issued' } } },
      },
      '/api/v1/auth/google/start': {
        get: { summary: 'Start Google OAuth 2.0 PKCE S256 flow', tags: ['Auth'], responses: { '200': { description: 'Google authorizationUrl & state' } } },
      },
      '/api/v1/auth/google/callback': {
        post: { summary: 'Complete Google OAuth 2.0 PKCE S256 callback', tags: ['Auth'], responses: { '200': { description: 'Session issued' }, '401': { description: 'MFA_TOTP_REQUIRED with mfaChallengeToken' } } },
      },
      '/api/v1/users/me': {
        get: { summary: 'Get authenticated tenant profile', tags: ['Users'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Tenant profile' } } },
        patch: { summary: 'Update authenticated tenant profile', tags: ['Users'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Updated profile' } } },
      },
      '/api/v1/users/me/sessions': {
        get: { summary: 'List active & historical web sessions', tags: ['Users'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Session list' } } },
      },
      '/api/v1/plans': {
        get: { summary: 'List dual-currency (VND/USD) & dual-model (FIXED_DURATION/RECURRING) plans and provider capabilities', tags: ['Billing'], responses: { '200': { description: 'Public plan catalog' } } },
      },
      '/api/v1/subscriptions/me': {
        get: { summary: 'Get active subscription, compiled 17-feature entitlements & primary license', tags: ['Billing'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Subscription & entitlements' } } },
      },
      '/api/v1/subscriptions/trial': {
        post: { summary: 'Activate one-time 7-day FREE Demo Trial', tags: ['Billing'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Trial activated' } } },
      },
      '/api/v1/subscriptions/checkout': {
        post: { summary: 'Create idempotent checkout order via Payment Provider Adapter', tags: ['Billing'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Checkout session created (pending webhook settlement)' } } },
      },
      '/api/v1/subscriptions/cancel': {
        post: { summary: 'Cancel recurring subscription renewal', tags: ['Billing'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Cancellation recorded' } } },
      },
      '/api/v1/payments/webhook/{provider}': {
        post: { summary: 'Cryptographically verified & idempotent payment webhook receiver', tags: ['Payments'], responses: { '200': { description: 'Webhook processed' }, '401': { description: 'Invalid webhook signature' } } },
      },
      '/api/v1/payments/history': {
        get: { summary: 'List tenant orders, payment transactions, invoices & refunds', tags: ['Payments'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Payment ledger' } } },
      },
      '/api/v1/affiliate/me': {
        get: { summary: 'Get 15% non-withdrawable software time-extension balance & events', tags: ['Affiliate'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Affiliate ledger' } } },
      },
      '/api/v1/affiliate/extend-time': {
        post: { summary: 'Redeem 15% affiliate time credit to extend active subscription duration', tags: ['Affiliate'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Subscription extended' } } },
      },
      '/api/v1/licenses/me': {
        get: { summary: 'Get primary license & activated Ed25519 Windows devices', tags: ['Licensing'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'License overview' } } },
      },
      '/api/v1/licenses/activate': {
        post: { summary: 'Enroll Windows device with Ed25519 Proof-of-Possession & issue signed lease', tags: ['Licensing'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Device activated' } } },
      },
      '/api/v1/licenses/validate': {
        post: { summary: 'Revalidate device license & refresh Ed25519 signed lease', tags: ['Licensing'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Signed lease' } } },
      },
      '/api/v1/licenses/deactivate': {
        post: { summary: 'Deactivate device & revoke device sessions', tags: ['Licensing'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Device deactivated' } } },
      },
      '/api/v1/mt5/accounts': {
        get: { summary: 'List tenant zero-password MT5 accounts', tags: ['MT5'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'MT5 accounts' } } },
        post: { summary: 'Register MT5 account metadata (Zero-Password policy: rejects any password fields)', tags: ['MT5'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Registered PENDING_AGENT_PROOF' }, '400': { description: 'MT5_PASSWORD_UPLOAD_FORBIDDEN' } } },
      },
      '/api/v1/mt5/accounts/{id}/config': {
        patch: { summary: 'Update MT5 strategy, symbol & risk guard configuration within plan & global safety ceilings', tags: ['MT5'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Configuration updated' } } },
      },
      '/api/v1/trading/jobs': {
        get: { summary: 'List 11-state execution jobs', tags: ['Trading'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Execution jobs' } } },
        post: { summary: 'Submit idempotent trading control job', tags: ['Trading'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Job queued' } } },
      },
      '/api/v1/trading/kill-switch': {
        post: { summary: 'Trigger or unlatch Emergency Kill-Switch (available even on expired subscriptions)', tags: ['Trading'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Kill-switch latched/unlatched' } } },
      },
      '/api/v1/agent/token/refresh': {
        post: { summary: 'Rotate single-use device refresh token with Ed25519 signature & clone trap', tags: ['AgentGateway'], responses: { '200': { description: 'Rotated device session' }, '401': { description: 'Invalid or replayed token' } } },
      },
      '/api/v1/agent/mt5/verify-ownership': {
        post: { summary: 'Bind & prove local MT5 terminal ownership without uploading passwords', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Ownership verified (ONLINE)' } } },
      },
      '/api/v1/agent/poll': {
        post: { summary: '3-layer Ed25519 signed Agent poll for leases, clamped configs & queued jobs', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Poll bundle' }, '426': { description: 'Mandatory Agent upgrade required' } } },
      },
      '/api/v1/agent/heartbeat': {
        post: { summary: 'Report MT5 terminal connectivity, balance, equity, drawdown & open bot positions', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Heartbeat recorded & lease refreshed' } } },
      },
      '/api/v1/agent/events': {
        post: { summary: 'Ingest structured MT5 execution telemetry & diagnostic events', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Events ingested' } } },
      },
      '/api/v1/agent/jobs/{id}/ack': {
        post: { summary: 'Acknowledge delivered execution job (DELIVERED -> ACKNOWLEDGED/VALIDATING)', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Job acknowledged' } } },
      },
      '/api/v1/agent/jobs/{id}/start': {
        post: { summary: 'Synchronous Cloud CAS fence (VALIDATING -> EXECUTING) before broker order send', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Execution authorized' } } },
      },
      '/api/v1/agent/jobs/{id}/complete': {
        post: { summary: 'Report terminal execution outcome (SUCCEEDED/FAILED/UNKNOWN) or reconcile UNKNOWN job', tags: ['AgentGateway'], security: [{ AgentSignedAuth: [] }], responses: { '200': { description: 'Job settled' } } },
      },
      '/api/v1/releases/latest': {
        get: { summary: 'Latest signed Windows Agent installer metadata, SHA-256 & Lease Ed25519 Public Key', tags: ['Releases'], responses: { '200': { description: 'Release metadata' } } },
      },
      '/api/v1/admin/dashboard/summary': {
        get: { summary: 'Executive KPIs (currency-isolated VND/USD MRR & net 30d revenue) + system health (Requires ADMIN/SUPER_ADMIN + TOTP 2FA)', tags: ['Admin'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Executive dashboard summary' } } },
      },
      '/api/v1/admin/licenses/{id}/revoke': {
        post: { summary: 'Revoke license & active devices immediately (Audited)', tags: ['Admin'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'License revoked' } } },
      },
      '/api/v1/admin/releases': {
        post: { summary: 'Publish Authenticode-signed Windows Agent release metadata (SUPER_ADMIN + TOTP 2FA)', tags: ['Admin'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Release published' } } },
      },
      '/api/v1/admin/system/safety-limits': {
        get: { summary: 'Read Global Trading Safety Policy', tags: ['Admin'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Safety policy' } } },
        put: { summary: 'Update Global Trading Safety Policy (Audited + runtime propagation to Agent leases)', tags: ['Admin'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Updated safety policy' } } },
      },
      '/api/v1/admin/audit-logs': {
        get: { summary: 'Inspect SHA-256 hash-chained audit_logs & admin_actions with live chain verification', tags: ['Admin'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Audit ledger & chain status' } } },
      },
      '/api/v1/commodity/catalog': {
        get: { summary: 'Versioned MXV Silver & Commodity contracts (SI5CO, SIL, XC, XB), 120% MXV margins, FND cutoffs & 3-Tier Capital Routing policies (Feature-Flagged)', tags: ['Commodity'], responses: { '200': { description: 'Commodity catalog' } } },
      },
      '/api/v1/commodity/overview': {
        get: { summary: 'Tenant-isolated MXV accounts, active capital tiers, positions, orders & Bespoke Advisory profiles', tags: ['Commodity'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Tenant Commodity overview' } } },
      },
      '/api/v1/commodity/accounts': {
        post: { summary: 'Register zero-secret Paper/Demo MXV Commodity account and compute 3-Tier Capital classification', tags: ['Commodity'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Account registered with signed APEX-CMDTY-POLICY-V1' } } },
      },
      '/api/v1/commodity/accounts/{accountId}/simulate-routing': {
        post: { summary: 'Evaluate Silver-First 3-Tier Capital Suitability & Dynamic Silver Nano Down-Shift (SIL -> SI5CO)', tags: ['Commodity'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Routing verdict' } } },
      },
      '/api/v1/commodity/accounts/{accountId}/advisory/{profileId}/confirm': {
        post: { summary: 'Customer confirmation of Tier-3 (> 500M VND) Bespoke Advisory Portfolio Mandate', tags: ['Commodity'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Mandate confirmed' } } },
      },
      '/api/v1/commodity/accounts/{accountId}/kill-switch': {
        post: { summary: 'Latch/unlatch Commodity Kill-Switch and dispatch Emergency Close job', tags: ['Commodity'], security: [{ WebBearerJwt: [] }], responses: { '200': { description: 'Kill-switch updated' } } },
      },
      '/api/v1/commodity-agent/token/refresh': {
        post: { summary: 'Rotate device session for Commodity Agent (mints aud=commodity-agent JWT + APEX-LEASE-V1)', tags: ['CommodityAgentGateway'], responses: { '200': { description: 'Rotated session' } } },
      },
      '/api/v1/commodity-agent/poll': {
        post: { summary: 'Signed Commodity Agent poll for leases, APEX-CMDTY-POLICY-V1, MXV contract specs & CAS jobs', tags: ['CommodityAgentGateway'], security: [{ CommodityAgentSignedAuth: [] }], responses: { '200': { description: 'Commodity poll bundle' } } },
      },
      '/api/v1/commodity-agent/sync/state': {
        post: { summary: 'Sync normalized futures orders (including UNKNOWN timeout reconciliation), fills, positions & redacted events', tags: ['CommodityAgentGateway'], security: [{ CommodityAgentSignedAuth: [] }], responses: { '200': { description: 'State synchronized' } } },
      },
      '/api/v1/admin/commodity/advisory-profiles': {
        post: { summary: 'Publish audited Tier-3 (> 500M VND) Bespoke Advisory Portfolio Mandate (Requires ADMIN/SUPER_ADMIN + TOTP 2FA)', tags: ['AdminCommodity'], security: [{ WebBearerJwt: [] }], responses: { '201': { description: 'Advisory mandate published' } } },
      },
    },
  };
}
