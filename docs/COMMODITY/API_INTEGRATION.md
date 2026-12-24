# AUTO COMMODITY TRADER — API & CONNECTOR INTEGRATION SPECIFICATION (`API_INTEGRATION.md`)

- **Version**: `1.0.0` (`TASK 01` Deliverable)
- **Date**: `2026-12-23`

---

## 1. Internal SaaS REST API Contracts (`/api/v1/commodity*`)

All routes below are mounted ONLY when `COMMODITY_DOMAIN_ENABLED=true` (or via explicit test dependency option) and never overlap `/api/v1/mt5`, `/api/v1/trading`, or `/api/v1/agent`.

### 1.1 Customer & Admin Web Endpoints (`aud: 'web-api'` JWT + CSRF + PostgreSQL `FORCE RLS`)

| Method & Path | Role | Description |
|---|---|---|
| `GET /api/v1/commodity/catalog/instruments` | `USER` / `ADMIN` | Lists versioned MXV candidate contracts (`SI5CO`, `SIL`, `XC`, `XB`), tick specs, MXV `120%` margin metadata, session calendars, and `mandatory_close_at` (`Pre-FND`) cutoffs. |
| `GET /api/v1/commodity/catalog/capital-tiers` | `USER` / `ADMIN` | Returns active 3-Tier Capital Routing policies (`< 200M VND Silver Nano`, `200–500M VND Silver Micro & Mini Ags + Dynamic Nano Down-Shift`, `> 500M VND Bespoke Advisory`). |
| `GET /api/v1/commodity/accounts` | `USER` | Lists tenant's bound MXV/Commodity accounts, live equity in VND, assigned capital tier, margin utilization, open positions, and active risk/advisory profile. |
| `POST /api/v1/commodity/accounts` | `USER` | Registers pending MXV broker connection metadata (`providerCode`, `memberCode`, `externalAccountId`, `accountMode`, `baseCurrency`). **Rejects any password/secret key with `400 COMMODITY_SECRET_UPLOAD_FORBIDDEN`**. |
| `PATCH /api/v1/commodity/accounts/:accountId/risk-profile` | `USER` | Updates account risk parameters within plan/tier ceilings (`riskPerTradePct`, `dailyLossLimitPct`, `maxDrawdownPct`, `dynamicNanoDownshiftEnabled`). Never permits loosening capital-tier restrictions! |
| `POST /api/v1/commodity/accounts/:accountId/advisory/confirm` | `USER` | Customer explicitly confirms an Advisor-published Tier-3 (`> 500M VND`) `commodity_advisory_profiles` mandate (`profileVersion`, `checksumSha256`). |
| `POST /api/v1/commodity/accounts/:accountId/kill-switch` | `USER` / `ADMIN` | Immediately latches `kill_switch_latched = true` and enqueues a high-priority `KILL_SWITCH_STOP_NEW` or `EMERGENCY_CLOSE_POSITIONS` job for the Customer Commodity Agent. |
| `POST /api/v1/commodity/jobs` | `USER` | Submits an idempotent control job (`START_STRATEGY`, `STOP_STRATEGY`, `APPLY_POLICY`, `KILL_SWITCH_STOP_NEW`, `EMERGENCY_CLOSE_POSITIONS`, `RECONCILE_BROKER_STATE`). |
| `GET /api/v1/commodity/orders` & `/positions` & `/backtests` | `USER` | Paginated tenant-isolated order lifecycle history, fills, open positions, backtest runs, and read-only AI regime evaluations. |
| `POST /api/v1/admin/commodity/instruments` | `ADMIN` (MFA) | Publishes a new versioned `commodity_contract_specs` snapshot (e.g., updated MXV margin circular or monthly `FND` cutoff). |
| `POST /api/v1/admin/commodity/advisory-profiles` | `ADMIN` (MFA) | Creates/updates a Tier-3 (`> 500M VND`) Bespoke Advisory portfolio & risk mandate awaiting customer confirmation. |

### 1.2 Customer-Side Commodity Agent Gateway (`/api/v1/commodity-agent/*`)

Authenticated via **Device Ed25519 Canonical Signature** (`X-Device-Id`, `X-Timestamp`, `X-Nonce`, `X-Signature-Ed25519`) + short-lived 15-minute `Bearer` JWT (`aud: 'commodity-agent'`).

| Method & Path | Purpose |
|---|---|
| `POST /api/v1/commodity-agent/token/refresh` | Rotates `device_sessions` refresh token with Ed25519 PoP (preserving clone-detection family revocation trap) and mints `aud: 'commodity-agent'` access JWT + `APEX-LEASE-V1`. |
| `POST /api/v1/commodity-agent/enroll` | Enrolls/updates `commodity_agents` row bound to `(device_id, user_id)` and `license_activation_id`. |
| `POST /api/v1/commodity-agent/accounts/verify-ownership` | Confirms local broker/paper account connectivity (`balance`, `equity`, `marginUsed`, `marginAvailable`, `fxRateUsdVnd`), computes `assigned_capital_tier`, and returns `APEX-CMDTY-POLICY-V1` Ed25519-signed policy. |
| `POST /api/v1/commodity-agent/poll` | Heartbeat + fetches `APEX-LEASE-V1`, `APEX-CMDTY-POLICY-V1`, versioned instrument/FND catalog, and `FOR UPDATE SKIP LOCKED` control jobs. |
| `POST /api/v1/commodity-agent/heartbeat` | Appends `commodity_agent_heartbeats`, `commodity_account_snapshots`, and `commodity_risk_snapshots`. |
| `POST /api/v1/commodity-agent/sync/state` | Idempotently upserts `commodity_orders`, `commodity_fills`, `commodity_positions`, and redacted `commodity_execution_events`. |
| `POST /api/v1/commodity-agent/jobs/:jobId/ack` \| `/start` \| `/complete` | Enforces the 11-state Cloud CAS claim fence (`EXECUTING -> UNKNOWN` on ambiguous broker timeout). |

---

## 2. External Broker Connector Matrix & Compliance Gating

| Connector | Status in MVP | Gate Policy |
|---|---|---|
| `PaperSimConnector` (`PAPER_SIM`) | **Active Default** | Unblocked deterministic paper trading & chaos simulation for `SI5CO`, `SIL`, `XC`, `XB`. |
| `CqgWebApiConnector` (`CQG_WEBAPI`) | **Protocol Adapter Ready / Live Gated** | Uses WebSocket (`wss://`) + Protobuf schemas (`cl_order_id <= 64B`, `10 req/s/acct` throttle). Raises `BlockedApiGateError` unless official demo/member endpoint + `Gate A/D` flag are explicitly supplied. |
| `MemberGatewayConnector` (`MXV_MEMBER_GW`) | **Pluggable Stub / Live Gated** | Ready for MXV Trading Member REST/WS gateway contract; raises `BlockedApiGateError` until member API documentation & credentials are verified. |
