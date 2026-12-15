# SCALABILITY & INFRASTRUCTURE COST ESTIMATION (`SCALABILITY_AND_COST.md`)

- **Document ID**: `ARCH-12`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Explicit Workload Assumptions

Because **MT5 terminals and LightGBM/PyTorch 18D inference run on customer Windows machines** (`ADR-002`), cloud compute handles control-plane traffic only:
1. **Active Online Ratio**: `85%` of paying customers keep their Windows VPS Agent online 24/5.
2. **Heartbeat Cadence**: `1` request every `30s` per online Agent (`0.0333 RPS/agent`), `~1.2 KB` request + `~1.8 KB` signed response (`3 KB` round-trip).
3. **Job Long-Poll / Control Commands**: `1` long-poll renew every `15–25s` (piggybacked on `/api/v1/agent/poll` with heartbeat so total steady-state Agent polling rate is **`1` request per `20s` = `0.05 RPS/online agent`**!).
4. **Trading Events**: Average `6` trade lifecycle events per active MT5 account per trading day (`< 0.0001 RPS/agent`).
5. **Web Dashboard & Auth**: Average `25` API calls per active customer per day; Argon2id (`64 MiB`, `~80ms` CPU) invoked only on login/register/password-change.
6. **Payment Webhooks**: `1–2` webhook deliveries per customer per billing cycle.

---

## 2. Capacity Sizing Across 100 / 1,000 / 10,000 Customers

| Metric / Resource | Tier 1: **100 Customers** (~85 Online Agents) | Tier 2: **1,000 Customers** (~850 Online Agents) | Tier 3: **10,000 Customers** (~8,500 Online Agents) |
|---|---|---|---|
| **Steady-State Agent Poll RPS** | `~4.3 RPS` (`~12 RPS` peak) | `~42.5 RPS` (`~120 RPS` peak) | `~425 RPS` (`~1,200 RPS` peak) |
| **API Instances (`saas-api`)** | `1–2` x (`1 vCPU`, `1 GB RAM`) | `2` x (`2 vCPU`, `2 GB RAM`) | `4–6` x (`2 vCPU`, `4 GB RAM`) behind Load Balancer |
| **Background Worker (`saas-worker`)** | `1` x (`0.5 vCPU`, `512 MB RAM`) | `1` x (`1 vCPU`, `1 GB RAM`) | `2` x (`2 vCPU`, `2 GB RAM`) |
| **PostgreSQL 16 Sizing** | `1 vCPU`, `1–2 GB RAM`, `20 GB NVMe` | `2 vCPU`, `4 GB RAM`, `50 GB NVMe` + PgBouncer | `4–8 vCPU`, `16 GB RAM`, `250 GB NVMe` (HA Standby + 1 Read Replica + Partitioned `agent_heartbeats`) |
| **Redis 7 Sizing** | `256 MB` (or PG fallback at launch) | `512 MB` HA | `2 GB` HA Cluster (nonce cache + rate limits + queue) |
| **Monthly Network Egress** | `~30 GB / mo` | `~300 GB / mo` | `~3.0 TB / mo` |
| **Database Storage Growth / Mo** | `~0.4 GB / mo` (with 14d raw heartbeat retention) | `~3.5 GB / mo` | `~32 GB / mo` |
| **Object Storage (R2/S3)** | `< 5 GB` (installers + backups + PDFs) | `~25 GB` | `~200 GB` |

*(Optimization note at `10,000` customers: `agents.last_heartbeat_at` is updated in-place or batched via Redis every 20s while historical `agent_heartbeats` samples are written once every 5 minutes or on state change, reducing PostgreSQL write IOPS by `15x` without losing `<= 30s` live liveness accuracy!)*

---

## 3. Monthly Infrastructure Cost Estimation (Fixed vs. Variable)

*Basis of figures: Published 2025/2026 list pricing ranges for Cloudflare (Free/Pro + R2 `\$0.015/GB` zero egress), Vercel Pro / Cloudflare Pages, Render / Railway / AWS Lightsail-ECS Linux containers, Managed PostgreSQL (Render / Neon / Supabase / RDS), Resend transactional email (`\$0–\$20` for `3k–50k` emails), and Sentry Team (`\$0–\$26`). Payment gateway processing fees (`~1.5%–3.9%` of GMV) are pass-through revenue costs excluded from cloud infra.*

| Cost Category | **100 Customers** (USD/mo) | **1,000 Customers** (USD/mo) | **10,000 Customers** (USD/mo) |
|---|---:|---:|---:|
| **Frontend CDN & Edge WAF** (Cloudflare + Pages/Vercel) | \$0 – \$20 | \$20 – \$40 | \$40 – \$120 |
| **Backend API + Worker Compute** | \$14 – \$25 | \$50 – \$85 | \$240 – \$420 |
| **Managed PostgreSQL 16 + Automated Backups** | \$15 – \$25 | \$45 – \$90 | \$280 – \$550 |
| **Managed Redis 7** | \$0 – \$10 | \$15 – \$30 | \$60 – \$120 |
| **Object Storage (Cloudflare R2 — Installers, Invoices, DB Backups)** | \$1 – \$3 | \$3 – \$8 | \$15 – \$35 |
| **Transactional Email + Monitoring/Sentry** | \$0 – \$20 | \$20 – \$46 | \$80 – \$160 |
| **Estimated Fixed Base Floor** | **~\$30 / mo** | **~\$120 / mo** | **~\$450 / mo** |
| **Estimated Total Monthly Cloud Cost** | **\$30 – \$103 / mo** | **\$153 – \$299 / mo** | **\$715 – \$1,405 / mo** |
| **Marginal Cloud Cost per Active Customer** | **~\$0.30 – \$1.03 / user** | **~\$0.15 – \$0.30 / user** | **~\$0.07 – \$0.14 / user** |

Against `$50–$100 / month` (`BASIC` / `PRO`) subscription pricing, infrastructure COGS sits below **`0.3% – 2.0%` of gross revenue**, validating the strong unit economics of Customer-Side MT5 Execution (`ADR-002`).
