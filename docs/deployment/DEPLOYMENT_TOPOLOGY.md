# PRODUCTION DEPLOYMENT TOPOLOGY (`DEPLOYMENT_TOPOLOGY.md`)

- **Document ID**: `DEP-ARCH-02`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Production Network & Service Topology

```mermaid
flowchart TB
    subgraph Internet["Public Internet"]
        Browser["Customer / Admin Browser"]
        WinVPS["Customer Windows PC / VPS\n(MT5 Terminal + ApexSniperVIP Agent)\nOutbound HTTPS 443 Only"]
        PayGW["Payment Gateways\n(Stripe, PayPal, MoMo, VNPay, SePay)"]
    end

    subgraph Cloudflare["Cloudflare Edge Network"]
        DNS["DNS + Universal TLS 1.3 + HSTS"]
        WAF["WAF + DDoS + Per-Route Rate Rules"]
        R2["Cloudflare R2 Object Storage\n(Signed .EXE Releases, Invoices, Encrypted Backups)"]
    end

    subgraph FrontendCDN["Vercel / Cloudflare Pages"]
        SPA["fx-bot-web React 19 Static Bundle\n(www / app.yourdomain.com)"]
    end

    subgraph PrivateVPC["Cloud Region ap-southeast-1 (Singapore Private Network)"]
        LB["HTTPS Ingress / Load Balancer\n(api.yourdomain.com)"]
        API1["saas-api Instance 1 (Docker Node 22)"]
        API2["saas-api Instance 2 (Docker Node 22)"]
        Worker["saas-worker Instance (Docker Node 22)\n(Expiry Sweeps, Emails, Reconciler)"]
        PG[("Managed PostgreSQL 16 Primary + Standby\n(Private IP Only - No Public Access)\nRole: app_login -> app_rw + FORCE RLS")]
        Redis[("Managed Redis 7\n(Private IP Only - Nonce Cache, Rate Limit, Queue)")]
    end

    Browser --> DNS --> WAF
    WinVPS -->|"Outbound TLS 1.3"| DNS
    PayGW -->|"Signed Webhooks"| DNS
    WAF -->|"app / www"| SPA
    WAF -->|"api.yourdomain.com"| LB
    WAF -->|"cdn / releases"| R2
    LB --> API1 & API2
    API1 & API2 --> PG & Redis & R2
    Worker --> PG & Redis & R2
```

---

## 2. Subdomain & Routing Plan

| Domain | Target | Security Policy |
|---|---|---|
| `www.<domain>` / `<domain>` | Frontend SPA (`LandingPage`) | Public HTTPS, HSTS preload, strict CSP. |
| `app.<domain>` | Frontend SPA (`Customer & Admin Dashboard`) | Authenticated API calls to `api.<domain>` with `SameSite=Strict` / exact-origin CORS (**`app.<domain>` and `api.<domain>` MUST share the same registrable eTLD+1 root domain so `SameSite=Strict` refresh cookies transmit cleanly**). |
| `api.<domain>` | `saas-api` Load Balancer (`/api/v1/*`) | TLS 1.3, Cloudflare WAF, body size limits (`64 KB` JSON, `256 KB` raw webhook), `X-Request-Id`. |
| `releases.<domain>` | Cloudflare R2 Public Release Bucket | Read-only signed `.exe` installers & Ed25519 `latest.json` manifest. |
