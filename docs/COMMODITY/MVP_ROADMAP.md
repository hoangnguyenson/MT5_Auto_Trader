# AUTO COMMODITY TRADER — 8-WEEK MVP ROADMAP & EXECUTION TRACKER (`MVP_ROADMAP.md`)

- **Version**: `1.0.0` (`TASK 01` Deliverable)
- **Date**: `2026-12-23`

| Phase / Task | Engineering Deliverables | Compliance & Quality Gate |
|---|---|---|
| **Week 1 (`TASK 00` & `TASK 01`)** | Read-only FX audit (`72/72` DB/Security + `8/8` Agent baseline pass), Technical Architecture, Silver-First 3-Tier Capital Routing Specification, API/Legal Verification Checklist. | FX zero-regression verified; `Gates A/B/C` questionnaire dispatched to MXV Member, CQG & Legal Counsel. |
| **Week 2 (`TASK 02` & `TASK 03`)** | Additive PostgreSQL 16 migrations (`0003` & `0004` with `FORCE RLS` & down-migrations), `TradingConnector` abstraction, deterministic `PaperSimConnector` (`SI5CO`, `SIL`, `XC`, `XB`), and gated `CqgWebApiConnector` / `MemberGatewayConnector` protocol adapters. | Rollback & `db:backup-drill` pass; zero fake production endpoints (`BlockedApiGateError` enforced). |
| **Week 3 (`TASK 04` & `TASK 05`)** | Customer-side `Commodity Agent` (Windows DPAPI vault, Ed25519 lease & policy verifier, SQLite WAL journal, outbound signed sync) + `Market Data Engine` (`Decimal` quotes/bars, ACM/COMEX/CBOT session calendar, stale/gap/out-of-order quality checks). | Zero cloud secret custody; zero synthetic gap-fill quotes. |
| **Week 4 (`TASK 06`)** | Dual-Layer Risk Engine (`<200M SI5CO Nano` / `200-500M SIL Micro + Dynamic Nano Down-Shift + Mini Ags` / `>500M Signed Bespoke Advisory`, MXV `120%` margin guard, `Pre-FND` cutoff, fat-finger, Kill-Switch) + 9-state Order FSM & `UNKNOWN` timeout reconciler. | All risk, idempotency, timeout-reconciliation, and emergency-close tests pass. |
| **Week 5–6 (`TASK 07`)** | Silver Futures Indicator Pipeline (`0.005` tick math), `SilverTrendPullbackBreakoutStrategy`, Fee/Slippage/Session/`FND`-Rollover Backtester, Walk-Forward Evaluator, and Governed Level-2 AI Market Regime Classifier. | Reproducible backtest & AI evaluation reports; AI locked out of bypassing Risk Guard or auto-live deploy. |
| **Week 7 (`TASK 08`)** | Shared SaaS Backend `/api/v1/commodity*` & `/api/v1/commodity-agent*` routers (`COMMODITY_DOMAIN_ENABLED` feature flag), entitlement compilation, OpenAPI 3.1 spec, and React 19 Commodity & Silver Advisory UI in `fx-bot-web`. | End-to-end SaaS tenant isolation (`FORCE RLS` IDOR tests) + `fx-bot-web` production bundle build. |
| **Week 8 (`TASK 09`)** | Chaos/failure simulations (broker disconnect, cloud loss, ambiguous order timeout, position drift, license revocation), security audit, PostgreSQL 16 backup/restore drill, full FX regression check, and MVP Release Candidate packaging. | MVP Acceptance Criteria 100% green; live trading remains gated behind `Gates A–E`. |
