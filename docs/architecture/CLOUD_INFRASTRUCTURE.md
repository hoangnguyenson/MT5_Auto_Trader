# CLOUD INFRASTRUCTURE REFERENCE (`docs/architecture/CLOUD_INFRASTRUCTURE.md`)

Canonical cloud infrastructure specification is maintained in [CLOUD_INFRASTRUCTURE.md](file:///d:/MT5_Auto_Trader/docs/deployment/CLOUD_INFRASTRUCTURE.md) (`DEP-ARCH-01`, `ADR-010`):
- **Edge & Object Storage**: Cloudflare DNS/TLS 1.3/WAF + Cloudflare R2 (zero-egress signed installer releases, invoice PDFs, encrypted `pg_dump` backups).
- **Frontend SPA**: Vercel / Cloudflare Pages static hosting (`fx-bot-web`).
- **Backend & Workers**: Dockerized Node.js 22 TypeScript Modular Monolith (`saas-api` + `saas-worker`) in `ap-southeast-1` (Singapore) on Render (scaling to AWS ECS Fargate + RDS Multi-AZ above `3,000–10,000` customers).
- **Private Data Plane**: Managed PostgreSQL 16 (`app_login -> app_rw` with `FORCE ROW LEVEL SECURITY`) + Managed Redis 7 inside private VPC with zero public Internet exposure.
