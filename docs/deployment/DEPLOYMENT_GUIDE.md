# Production Deployment Guide — AURA FX / APEX SNIPER SaaS

## 1. Deployment Architecture Overview

Per **ADR-001 (Modular Monolith)** and **ADR-002 (Customer-Side MT5 Execution)**:
- **Cloud Control Plane (Linux / Docker)**:
  - **React 19 Web SPA (`fx-bot-web`)**: Static assets served via CDN / Edge (Cloudflare Pages / Vercel / Nginx) forwarding `/api/*` over HTTPS to the Backend API.
  - **Modular Monolith API (`backend/`)**: Containerized Node.js 22 LTS service running behind a TLS-terminating reverse proxy (Cloudflare + Caddy/Nginx/ALB).
  - **PostgreSQL 16.6**: Managed PostgreSQL 16 (or dedicated persistent volume in Docker Compose) isolated on a private internal network (`internal_data`) with **zero public Internet port exposure** and **5-role `FORCE ROW LEVEL SECURITY`**.
  - **Redis 7.4**: Internal-only durability/coordination store on private network (`internal_data`) with `--requirepass` and AOF persistence.
- **Customer Execution Plane (Customer Windows 10/11 PC or Windows VPS)**:
  - Official broker MetaTrader 5 terminal + Python 18D AI Strategy Engine + `agent/` Safety & Cloud Lease Wrapper (`outbound HTTPS 443` only; zero inbound ports).

---

## 2. Environment Separation

Never share databases, signing keys, or payment webhook secrets across environments:
1. **Development (`NODE_ENV=development`)**: Local PostgreSQL 16.6 (`127.0.0.1:55432`), Vite dev proxy (`localhost:5173 -> localhost:4000`), `SANDBOX_SIM` enabled for local QA.
2. **Staging (`NODE_ENV=staging`)**: Containerized deployment connected to isolated Staging PostgreSQL 16 and payment provider sandboxes (Stripe Test Mode, PayPal Sandbox, VNPay/MoMo/SePay Sandbox).
3. **Production (`NODE_ENV=production`)**: Strict TLS, `SANDBOX_SIM` disabled (`403 SANDBOX_PROVIDER_DISABLED_IN_PROD`), live merchant webhooks, hardware/KMS-backed Ed25519 & AES-256-GCM keys, automated off-site encrypted backups.

---

## 3A. Railway 1-Click Auto-Bootstrap Deployment (Zero Manual `psql`)

The repository includes first-class **Railway** support (`railway.toml`, `Dockerfile.railway`, `backend/railway.toml`, and `backend/src/db/railway_bootstrap.ts`) so deploying from either the repository root or `backend/` automatically provisions the entire 5-role PostgreSQL 16 `FORCE RLS` architecture on first boot:

1. **Create Project & Add PostgreSQL 16 on Railway**:
   - Click **New Project** -> **Add PostgreSQL** (and optionally **Add Redis**).
   - Click **New** -> **GitHub Repo** and select this repository (works directly from root via `railway.toml` -> `Dockerfile.railway`, or with `Root Directory = backend`).
2. **Set Environment Variables on the API Service**:
   - `DATABASE_URL`: `${{Postgres.DATABASE_URL}}` *(Railway variable reference — uses Railway's private WireGuard network `postgres.railway.internal:5432`)*.
   - `JWT_ED25519_PRIVATE_KEY_PEM`, `JWT_ED25519_PUBLIC_KEY_PEM`, `LEASE_ED25519_PRIVATE_KEY_PEM`, `LEASE_ED25519_PUBLIC_KEY_PEM`, `TOTP_AES256_KEY_HEX` *(generated via Step 1 below)*.
   - `FRONTEND_ORIGINS`: `https://<your-web-domain>`
   - *(Optional)* `APP_LOGIN_PASSWORD` & `APP_MIGRATOR_PASSWORD`: Explicit secrets for the non-superuser roles (if omitted, deterministic 256-bit HMAC-SHA256 role passwords are automatically derived across replicas).
   - *(Optional)* `INITIAL_SUPER_ADMIN_EMAIL`: Your registered founder email to automatically receive the audited `SUPER_ADMIN` role on boot (TOTP 2FA is still strictly required before accessing `/api/v1/admin/*`).
3. **What Happens Automatically on Container Boot**:
   - `RAILWAY_ENVIRONMENT` triggers `bootstrapDatabaseIfConfigured()` under a cluster-wide `pg_advisory_lock(2026121588)`.
   - Provisions all 5 roles (`app_migrator`, `app_rw`, `app_login`, `app_audit_definer`, `app_lookup_definer`) + `pgcrypto` + `SCHEMA public` ownership.
   - Executes `0001_initial_foundation.sql` and `0002_triggers_roles_and_rls.sql` **as `app_migrator`**.
   - **Closes the superuser bootstrap connection immediately** and switches the runtime Express `pg.Pool` strictly to **`app_login` (`NOSUPERUSER`, `NOBYPASSRLS`)**, seeds the `VND`/`USD` plan catalog idempotently, verifies `assertRuntimePoolLeastPrivilege(pool)` + `41`-table `FORCE RLS` + SHA-256 `audit_logs` chain, and begins serving `/health/ready` (`200 OK`).

---

## 3. Step-by-Step Production Deployment (Self-Hosted Docker Compose / Cloud VPS)

### Step 1 — Provision Secrets & Asymmetric Keypairs
Generate two distinct Ed25519 keypairs (one for `JWT_*`, one for `LEASE_*`) and a 256-bit hex key for `TOTP_AES256_KEY_HEX`:
```bash
node -e "
const crypto = require('crypto');
for (const label of ['JWT', 'LEASE']) {
  const { privateKey, publicKey } = crypto.generateKeyPairSync('ed25519');
  console.log(label + '_PRIVATE:\n' + JSON.stringify(privateKey.export({ type: 'pkcs8', format: 'pem' })));
  console.log(label + '_PUBLIC:\n' + JSON.stringify(publicKey.export({ type: 'spki', format: 'pem' })));
}
console.log('TOTP_AES256_KEY_HEX=' + crypto.randomBytes(32).toString('hex'));
"
```
Copy `backend/.env.example` to `backend/.env.production` (mode `0600`, never committed to Git). Notice that the runtime `api` container only requires `DATABASE_URL` (`app_login` — `NOSUPERUSER`, `NOBYPASSRLS`) and does **not** need `MIGRATION_DATABASE_URL` (`app_migrator`) persisted in `.env.production`.

### Step 2 — Boot Private Data Stores & Run Containerized Migrations + Seed
Because `postgres` and `redis` attach exclusively to the isolated `internal_data` Docker network (`internal: true`, zero host ports), bring up the data stores first, execute the one-off migration & catalog seed job inside the Docker network using `node --experimental-strip-types`, and then start the non-root `api` container:
```bash
export POSTGRES_SUPERUSER_PASSWORD="<strong-pg-superuser-password>"
export POSTGRES_MIGRATOR_PASSWORD="<strong-migrator-password>"
export POSTGRES_APPLOGIN_PASSWORD="<strong-applogin-password>"
export REDIS_PASSWORD="<strong-redis-password>"

# 1. Start internal PostgreSQL 16.6 (auto-runs 00-init-roles.sh) & Redis 7.4
docker compose up -d postgres redis

# 2. Build API image & run reproducible migrations + idempotent catalog seed inside internal_data network
docker compose build api
docker compose run --rm \
  -e MIGRATION_DATABASE_URL="postgresql://app_migrator:${POSTGRES_MIGRATOR_PASSWORD}@postgres:5432/apex_sniper_saas" \
  api npm run db:init

# 3. Start production API container (runs strictly as USER node using DATABASE_URL = app_login)
docker compose up -d api
```

### Step 3 — Configure HTTPS / TLS Reverse Proxy & Firewall
1. **Firewall (UFW / Security Group)**: Allow inbound TCP `443` (and `80` solely for HTTP->HTTPS redirect) and restricted admin SSH via VPN/allowlist. Block all direct external traffic to ports `4000`, `5432`, and `6379`.
2. **Reverse Proxy (Caddy / Nginx)**:
   - Terminate TLS 1.2/1.3 with automated certificates.
   - Forward `X-Forwarded-For` and `X-Forwarded-Proto: https` (`TRUST_PROXY=1` is set on the API).
   - Preserve raw request bodies unmodified on `/api/v1/payments/webhook/*` and `/api/v1/agent/*` so HMAC/Ed25519 body digests verify cleanly.

### Step 4 — Build & Deploy React 19 Frontend (`fx-bot-web`)
```bash
cd fx-bot-web
npm ci
npx tsc --noEmit
npx vite build
```
Publish `dist/` to Cloudflare Pages / Vercel / Nginx static root and route `/api/*` to `https://api.aurafx.io/api/*` (same-site origin or explicit `FRONTEND_ORIGINS` allowlist with credentials).

### Step 5 — Post-Deploy Smoke & Health Verification
```bash
curl -fsS https://api.aurafx.io/health/live
curl -fsS https://api.aurafx.io/health/ready
curl -fsS https://api.aurafx.io/api/v1/releases/latest
```
Verify in the Admin Console (`SUPER_ADMIN` + TOTP 2FA) that `database: "CONNECTED"` and `chainVerification.valid: true`.

---

## 4. Rollback Procedure

1. **Application Container Rollback (< 60 seconds)**:
   - Re-tag or redeploy the previous immutable container image digest:
     ```bash
     docker compose stop api
     IMAGE_TAG=<previous-git-sha> docker compose up -d api
     ```
   - Verify `/health/ready` returns `200 OK`.
2. **Database Rollback Policy**:
   - Forward-compatible additive migrations allow immediate API container rollback without touching data.
   - Never run destructive `DROP TABLE` / `TRUNCATE` on production financial or audit tables.
   - If a catastrophic data corruption event requires point-in-time recovery, put the API in maintenance mode (or halt new trades via Global Safety Policy), then execute the tested `pg_restore` procedure in `docs/deployment/BACKUP_AND_RECOVERY.md`.
