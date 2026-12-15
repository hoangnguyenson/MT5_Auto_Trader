# CLOUD INFRASTRUCTURE EVALUATION & ARCHITECTURE (`CLOUD_INFRASTRUCTURE.md`)

- **Document ID**: `DEP-ARCH-01`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Provider Evaluation Matrix (`ADR-010`)

The cloud stack hosts **Stateless Frontend SPA + Node.js 22 Modular Monolith (`saas-api` & `saas-worker`) + Managed PostgreSQL 16 + Redis 7 + Object Storage** (zero Windows MT5 hosting in cloud):

| Provider | Role Evaluated | Fit With Existing Code & Workload | Pros | Limitations / Risks | Decision |
|---|---|---|---|---|---|
| **Cloudflare** (DNS, WAF, Pages/CDN, R2) | Edge Security, Static SPA, Object Storage | Excellent for Vietnam + global low-latency edge, DDoS/WAF protection, and zero-egress `.exe` installer distribution (`R2`). | `$0` egress on R2 (`Setup_Apex_Sniper_VIP.exe` downloads never spike bandwidth bills); enterprise WAF & rate limiting. | Cloudflare Workers V8 isolates don't run full Node native Argon2id + persistent TCP `pg.Pool` cleanly without Hyperdrive/rewrites. | **SELECTED for Edge DNS/WAF + R2 Object Storage** |
| **Vercel** | Static React 19 SPA Hosting (NOT Stateful Backend!) | `fx-bot-web` is already deployed on Vercel (`aura-fx-pro.vercel.app`). | Zero-config React/Vite previews & global CDN. | **Unsuitable for stateful backend**: Serverless cold starts, `10–60s` execution caps break `15s` Agent long-polling & durable workers, `/tmp` disk caused `SEC-CRIT-05`. | **SELECTED for Frontend SPA Only** (or Cloudflare Pages) |
| **Render** | Containerized Backend (`saas-api`, `saas-worker`), Managed PostgreSQL 16, Redis | **Strongest Day-1 Commercial Launch Fit**: Native Singapore (`ap-southeast-1`) region (`~25–35ms` latency to Vietnam & Asian MT5 VPS hubs), private internal VPC networking (` PostgreSQL` & `Redis` have zero public IP), native `Dockerfile` deploys, automated daily PG backups + PITR. | Minimal DevOps overhead for a 1-person / small-team SaaS launch; predictable monthly cost (`~$45–$90/mo`). | Slightly higher per-vCPU unit cost than raw AWS ECS beyond `10,000+` customers (easy Docker migration path). | **SELECTED Primary Backend/DB/Worker Platform for Launch** |
| **Railway** | App + DB PaaS | Good developer UX, supports Docker + Postgres + Redis. | Fast deploys, usage-based billing. | Fewer compliance controls & PITR maturity than Render Pro / AWS RDS at financial SaaS tier. | Viable Secondary Dev/Staging Alternative |
| **Supabase** | Managed Postgres + Auth | Provides Postgres 15/16 + RLS. | Built-in studio & pooling. | Coupling custom financial RBAC, Ed25519 device sessions, and custom PL/pgSQL hash-chain triggers to Supabase GoTrue Auth adds friction. | Not needed when using Managed PostgreSQL 16 directly |
| **AWS / GCP / Azure** | Full Hyperscaler (`ECS Fargate` + `RDS Multi-AZ` + `ElastiCache` + `KMS`) | Enterprise-grade Singapore/Tokyo regions. | Cloud KMS hardware key protection, Multi-AZ RDS automatic failover, fine-grained VPC IAM. | High initial Terraform/VPC/ALB complexity and baseline cost (`~$180–$350/mo` idle) before first 100 customers. | **SELECTED Target Scale-Up Tier (`>= 3,000–10,000` customers)** |

---

## 2. Network Security, Backup, Recovery & Rollback Architecture

1. **Private Data Plane (Zero Public Database / Redis Exposure)**:
   - PostgreSQL 16 and Redis 7 bind **exclusively to the private internal VPC network**. Only `saas-api` and `saas-worker` (connecting as non-superuser `app_login`) and an authenticated bastion/migration runner (`app_migrator`) can reach port `5432`.
2. **Secret Management**:
   - All secrets (`DATABASE_URL`, `JWT_ED25519_PRIVATE_KEY_PEM`, `LEASE_ED25519_PRIVATE_KEY_PEM`, `TOTP_ENC_KEY_BASE64`, `STRIPE_WEBHOOK_SECRET`, `MOMO_SECRET_KEY`, `VNPAY_HASH_SECRET`, `RESEND_API_KEY`) are injected via encrypted platform secret manager / KMS — **never** stored in Git, Docker images, or database tables (`SEC-CRIT-04/07` fix).
3. **Automated Backups & Tested Restoration**:
   - Continuous PostgreSQL WAL archiving (Point-in-Time Recovery, **`RPO <= 5 minutes`**) + nightly encrypted `pg_dump -Fc` uploaded to Cloudflare R2 bucket (`immutable 30-day retention lock`).
   - Automated monthly (and pre-launch `TASK 12`) restoration drill verifying `pg_restore` into an isolated staging DB + `verifyAuditLogHashChain()` check (**`RTO <= 30 minutes`**).
4. **CI/CD & Safe Rollback**:
   - GitHub Actions pipeline runs `tsc --noEmit` -> `vitest` (against real PostgreSQL 16 service container) -> Python `unittest` (mocked MT5) -> secret scan -> Docker image build.
   - Forward-compatible expand/contract database migrations run prior to zero-downtime rolling container swap; `/api/v1/health/ready` gate automatically rolls back to the previous immutable image digest if health checks fail within `60s`.
