# DEPLOYMENT TOPOLOGY REFERENCE (`docs/architecture/DEPLOYMENT_TOPOLOGY.md`)

Canonical network & subdomain deployment topology is maintained in [DEPLOYMENT_TOPOLOGY.md](file:///d:/MT5_Auto_Trader/docs/deployment/DEPLOYMENT_TOPOLOGY.md) (`DEP-ARCH-02`):
- **Public Domains**: `www.<domain>` (Marketing), `app.<domain>` (Customer/Admin SPA), `api.<domain>` (Versioned `/api/v1/*` Backend & Webhook Ingress), `releases.<domain>` (Signed `.EXE` & Manifest CDN).
- **Customer Windows Agent**: Initiates outbound-only HTTPS TLS 1.3 connections to `api.<domain>` and `releases.<domain>` with zero inbound ports on customer PCs/VPS instances.
- **Internal VPC**: `saas-api` and `saas-worker` communicate privately over TLS with PostgreSQL 16 and Redis 7.
