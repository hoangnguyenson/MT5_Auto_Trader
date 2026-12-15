# ENVIRONMENT SEPARATION STRATEGY (`ENVIRONMENT_STRATEGY.md`)

- **Document ID**: `DEP-ARCH-03`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Strict Three-Environment Isolation Matrix

| Dimension | **Development (`development`)** | **Staging (`staging`)** | **Production (`production`)** |
|---|---|---|---|
| **Purpose** | Local engineering & automated unit/integration test runs. | Pre-release E2E validation with real payment sandboxes & MT5 Demo accounts. | Live commercial customer traffic & real payments. |
| **Backend & Frontend** | `localhost:4000` (`backend/`) + `localhost:5173` (`fx-bot-web`) | `api-staging.<domain>` + `staging.<domain>` | `api.<domain>` + `app.<domain>` |
| **PostgreSQL 16** | Dedicated local PostgreSQL 16 TCP instance (`127.0.0.1:55432`, isolated dev DB + disposable test DBs) | Isolated Staging Managed PostgreSQL 16 (synthetic data only — **never** production PII) | Dedicated HA Managed PostgreSQL 16 (`PITR` + nightly encrypted R2 backups) |
| **Cryptographic Keys** | Dev-only generated Ed25519 & AES keys (`.env`, gitignored) | Dedicated Staging Ed25519 & AES keys in Staging Secret Store | Production KMS/Secret-Manager keys (`kid`-versioned, rotation-ready) |
| **Payment Gateways** | Deterministic `SANDBOX_SIM` signed webhook adapter + local test cards | Official Provider Sandboxes (Stripe Test Mode, PayPal Sandbox, MoMo/VNPay UAT) | Live Verified Merchant Credentials (strictly webhook-verified) |
| **MT5 Trading Rules** | **Mocked MT5 IPC** in all automated tests (**zero live/demo broker network calls in CI**) | Dedicated **MT5 Demo Account ONLY** (`trade_mode == DEMO` enforced) | Customer's own Windows PC/VPS MT5 accounts (`DEMO` or `REAL` per plan entitlement) |
| **Seed Data Policy** | Roles, permissions, `VND`/`USD` plan catalog; optional clearly marked dev fixtures in test runner only | Roles, permissions, `VND`/`USD` plan catalog; zero hardcoded weak passwords | **Catalog & RBAC definitions ONLY** (`roles`, `permissions`, `plans`, `plan_prices`, `entitlements`, `payment_providers`) — **zero fake users or test transactions** |
