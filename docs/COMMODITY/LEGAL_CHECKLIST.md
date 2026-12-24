# AUTO COMMODITY TRADER — LEGAL, DATA LICENSING & COMPLIANCE CHECKLIST (`LEGAL_CHECKLIST.md`)

- **Version**: `1.0.0` (`TASK 01` Deliverable)
- **Date**: `2026-12-23`
- **Disclaimer**: *This document is an engineering compliance & legal research checklist, NOT a legal opinion or confirmation of regulatory clearance. Written verification from qualified Vietnamese legal counsel, MXV, and the partnering MXV Trading Member is mandatory before enabling live production trading or commercial SaaS billing.*

---

## 1. Mandatory Pre-Production Compliance Gates (`Gates A -> E`)

| Gate | Scope | Current Status | Blocking Condition to Clear Before Production |
|---|---|---|---|
| **Gate A — API & Member Sponsorship** | Broker/Exchange Connectivity | **`BLOCKED / NEEDS CONFIRMATION`** | Written authorization from a licensed MXV Trading Member & CQG confirming customer-side third-party API order routing for `SI5CO` (ACM) and `SIL` / `XC` / `XB` (COMEX/CBOT), plus official sandbox/conformance credentials. |
| **Gate B — Market Data & AI Rights** | CME Group / ACM Data Licensing | **`BLOCKED / NEEDS CONFIRMATION`** | Written confirmation of per-subscriber display rights, customer-side Non-Display / Automated Trading calculation rights, historical bar storage retention, and AI regime-model evaluation permissions. |
| **Gate C — Vietnamese Legal Framework** | **Decree 302/2026/NĐ-CP** (effective `15/09/2026`, replacing Decrees `158/2006` & `51/2018`) + Commercial Law 2005 + MXV Regulations | **`NEEDS COUNSEL VERIFICATION`** | Written legal review confirming pure software-vendor classification (customer-owned MXV account, customer-side Windows Agent, zero fund/margin custody, zero copy-trading/discretionary management) and validating Tier-3 (`> 500M VND`) Bespoke Advisory workflow roles. |
| **Gate D — Production Conformance & Security** | Exchange/Member Certification | **`GATED (`COMMODITY_LIVE_TRADING_APPROVED=false`)`** | Pass CQG/Member conformance test suite (rate limits, `UNKNOWN` timeout reconciliation, Kill-Switch, `is_automated` order tags) + EV/OV Authenticode code-signed Windows installer. |
| **Gate E — Commercial & Tax Readiness** | SaaS Terms, Risk Disclosure, PDPD & Tax | **`NEEDS COUNSEL VERIFICATION`** | Vietnamese Terms of Service, prominent Commodity Futures Risk Disclosure (mandatory checkbox on activation), Decree `13/2023/NĐ-CP` (and applicable 2025–2026 Data Law provisions) personal data compliance, e-invoice/tax setup, and incident SLA. |

---

## 2. Technical Controls Enforcing Legal & Data Boundaries in Code

1. **Zero Fund Custody**: No deposit/margin custody tables exist for trading capital; SaaS billing charges strictly fixed/recurring software subscription fees.
2. **Tenant-Isolated Market Data (`No Cross-Customer Feed Sharing`)**: `commodity_market_bars` enforces `redistribution_scope = 'TENANT_PRIVATE'` under PostgreSQL `FORCE RLS` so one customer's broker data is never exposed to other tenants, with deterministic TTL/purge capability upon license expiry.
3. **Tier-3 (`> 500M VND`) Human-in-the-Loop Mandate**: Software blocks automated execution above `500M VND` unless both an authorized specialist publishes a versioned `commodity_advisory_profiles` record AND the account owner records explicit `customer_confirmed_at` consent.
4. **Live Trading Feature Flag OFF by Default**: Both backend (`COMMODITY_LIVE_TRADING_APPROVED=false`) and Customer Agent (`paper_mode_only=True`) reject `LIVE` order routing unless `Gate D` is explicitly unlocked.
