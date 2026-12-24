# TASK 00 — PROPOSED ARCHITECTURE (`Auto Commodity Trader` — Silver-First MXV Platform)

- **Audit Date**: `2026-12-23`
- **Architectural Mandate**: Maximize reuse of the verified `@apex-sniper/saas-backend` (`D:\MT5_Auto_Trader\backend`), React 19 Web SPA (`fx-bot-web`), and Windows DPAPI/Ed25519 Agent security framework while keeping **FX/MT5** and **Commodity/MXV** strictly domain-isolated and embedding the **Silver-First 3-Tier Capital Routing Strategy**.

---

## 1. Strategic Domain Design: Silver-First & 3-Tier Capital Architecture

Unlike generic retail bots that let small accounts trade oversized futures contracts, **Auto Commodity Trader** makes **Capital-Tier Suitability & Silver Microstructure** a first-class architectural invariant enforced at **both** Cloud Policy and Local Agent Risk Guard levels:

```mermaid
flowchart TD
     Eq["Live Account Snapshot (Equity Normalized to VND)"] --> TierEval{"Capital-Tier Policy Engine\n(Versioned DB Policy + Hysteresis Buffer)"}

    TierEval -->|"< 200,000,000 VND\n(TIER_1_NANO_UNDER_200M)"| T1["ONLY Silver Nano (SI5CO - ACM, 100 oz)\n• $0.50 / tick | Cash-settled\n• Hard-block SIL, Agri, Standard contracts\n• Max Margin Utilization <= 25%"]

    TierEval -->|"200,000,000 – 500,000,000 VND\n(TIER_2_MICRO_MINI_200M_500M)"| T2Check{"Dynamic Silver Margin Guard\nIs 1 lot SIL (1,000 oz) Initial Margin\n<= Max Margin Cap (e.g. 35-40% Equity)?"}

    T2Check -->|"Yes (Margin Buffer Safe\n& Before FND Cutoff)"| T2A["Allow Silver Micro (SIL - COMEX, 1,000 oz)\nOR Mini Agriculture (XC Mini Corn / XB Mini Soybean)\nOR Multi-lot Silver Nano (SI5CO)"]
    T2Check -->|"No (CME/MXV Volatility Margin Hike\nor FND Approaching)"| T2B["Auto Down-Shift Silver Exposure\nto 2–5 Lots Silver Nano (SI5CO, 200–500 oz)\nor Mini Agriculture (XC / XB)"]

    TierEval -->|"> 500,000,000 VND\n(TIER_3_BESPOKE_OVER_500M)"| T3["Bespoke Advisory Mode\n• Requires Ed25519-Signed Advisory Profile\n(commodity_advisory_profiles)\n• Advisor-approved portfolio + Customer confirmation"]
```

### Why Focusing on Silver (`SI5CO` + `SIL`) Gives the MVP a Major Structural Advantage
1. **Single Underlying Macro Driver, Two Granular Contract Scales**:
   - **Silver Nano (`SI5CO`, 100 oz)** and **Silver Micro (`SIL`, 1,000 oz)** track global Silver (`USD/troy oz`) with the exact same `0.005 USD/oz` tick increment (`$0.50/tick` vs `$5.00/tick`).
   - One deeply researched, walk-forward validated **Silver Futures Feature & Regime Pipeline** (session liquidity across Asian / London / COMEX NY open, US CPI/FOMC/NFP shock guard, volatility-adjusted ATR stops in ticks, and contract rollover/FND discipline) powers **both Tier 1 (`< 200M VND`) and Tier 2 (`200M–500M VND`)**!
2. **Dynamic Margin Down-Shift Solves `SIL` Margin Spikes**:
   - Because COMEX Micro Silver (`SIL`, 1,000 oz) margin × MXV `120%` can surge near `150M–220M VND/lot` when Silver prices/volatility spike, a static `200M VND -> 1 lot SIL` rule could expose a `210M VND` account to `> 80%` margin utilization. Our **Dynamic Margin Down-Shift Guard** automatically routes that Silver signal into `2–4 lots of SI5CO` (`200–400 oz`), giving fractional-like precision (`100 oz` steps) with full margin safety!

---

## 2. System Component Diagram (Grounded in Actual Codebase Stack)

```mermaid
flowchart TB
    subgraph WebUI["React 19 + TypeScript Web SPA (fx-bot-web)"]
        SharedUI["Shared Auth, MFA, Plans, Billing, Devices & Admin Shell\n(REUSE EXISTING)"]
        FXTab["Existing MT5 / Forex Dashboard\n(UNCHANGED)"]
        CmdtyTab["New Commodity & Silver Workspace (Feature-Flagged)\n• Tier Badge (<200M / 200-500M / >500M)\n• Margin & FND Rollover Gauge\n• Silver Backtest & Paper/Live Controls"]
    end

    subgraph Backend["Shared SaaS Backend — Node.js 22 + Express + Drizzle (D:\\MT5_Auto_Trader\\backend)"]
        CoreSaaS["Shared Platform Core (REUSE)\nAuth | RBAC | Billing/Payments | Licensing | Devices | SHA-256 Audit"]
        FXMod["Existing FX Domain (UNCHANGED)\n/api/v1/mt5 | /api/v1/trading | /api/v1/agent"]
        CmdtyMod["New Commodity Domain (FEATURE FLAG: COMMODITY_DOMAIN_ENABLED)\n/api/v1/commodity/* | /api/v1/commodity-agent/*\n• Instrument & FND Specs Service\n• Capital-Tier & Cloud Risk Policy Signer\n• Tier-3 Bespoke Advisory Approval Workflow\n• Commodity Job State Machine & Telemetry"]
    end

    subgraph PG16["PostgreSQL 16.6 (5-Role ACL + ENABLE & FORCE RLS)"]
        SharedDB[("Shared Tables (31)\nusers, plans, subscriptions,\nentitlements, licenses, devices,\naudit_logs...")]
        FXDB[("FX-Only Tables (10)\nagents, mt5_accounts,\ntrading_configurations,\nexecution_jobs...")]
        CmdtyDB[("New Commodity Tables (30)\ncommodity_instruments,\ncommodity_contract_specs,\ncommodity_accounts,\ncommodity_orders, commodity_fills,\ncommodity_risk_profiles,\ncommodity_advisory_profiles...")]
    end

    subgraph QuantWorker["Python 3.11 Quant, Backtest & Governed AI Package (commodity_quant/)"]
        MktEngine["Commodity Market Data & Session Normalizer\n(Decimal Quotes/Bars, Stale/Gap/Rollover Tags)"]
        SilverStrat["Silver-First Strategy & Futures Backtester\n(Tick/Multiplier/Fee/Slippage/Session/FND Rollover)"]
        AIRegime["Governed AI Regime & Evaluation Engine\n(Trend/Range/High-Vol Classification — Read-Only, No Auto-Live)"]
    end

    subgraph CustomerVPS["Customer Windows / VPS Host"]
        MT5Agent["Existing MT5 Execution Agent\n(agent/*.py + mt5_engine.py — UNCHANGED)"]
        subgraph CmdtyAgent["New Customer-Side Commodity Agent (commodity_agent/)"]
            Vault["Windows DPAPI Local Vault\n(Device Ed25519 Key + Local Broker Secret — Zero Cloud Custody)"]
            LeaseVer["Ed25519 Entitlement & Signed Risk Policy Verifier\n(<= 2h Offline Grace; Drain & Protect)"]
            LocalRisk["Local Agent Risk Guard (Mandatory Final Gate)\n• 3-Tier Capital & Dynamic Nano Down-Shift\n• MXV 120% Margin & Price-Band Check\n• Stale Feed & FND/Session Cutoff\n• SQLite WAL Pre-Send Order Journal & Kill-Switch"]
            ConnAbs["TradingConnector Abstraction\n• PaperSimConnector (MVP Default)\n• CqgWebApiConnector (wss:// + Protobuf, Gated)\n• MemberGatewayConnector (Pluggable)"]
        end
    end

    subgraph ExternalMXV["External Authorized MXV Member Ecosystem"]
        BrokerGW["CQG WebAPI / Member-Approved Gateway\n(Customer-Owned MXV Trading Account)"]
    end

    SharedUI --> CoreSaaS
    FXTab --> FXMod
    CmdtyTab --> CmdtyMod
    CoreSaaS --> SharedDB
    FXMod --> FXDB
    CmdtyMod --> CmdtyDB
    QuantWorker -.->|"Versioned Evaluation & Backtest Artifacts"| CmdtyMod

    MT5Agent -->|"HTTPS + Ed25519 PoP (/api/v1/agent)"| FXMod
    CmdtyAgent -->|"Outbound HTTPS + Ed25519 PoP (/api/v1/commodity-agent)"| CmdtyMod
    Vault --- LeaseVer
    LeaseVer --- LocalRisk
    LocalRisk --> ConnAbs
    ConnAbs -->|"wss:// / TLS (Demo/Paper by default; Live gated)"| BrokerGW
```

---

## 3. Deployment Topology Diagram

```mermaid
flowchart LR
    subgraph CloudHost["Production Cloud Host (Docker Compose / Railway)"]
        Proxy["TLS Reverse Proxy\n(Cloudflare / Caddy / Nginx — HTTPS 443)"]
        API["Node.js 22 Modular Monolith Container\n(127.0.0.1:4000, non-root USER node)"]
        PG[("PostgreSQL 16.6\n(internal_data network only\napp_login -> app_rw FORCE RLS)")]
        Redis[("Redis 7.4\n(internal_data network only\nRate-limit & Nonce Replay Store)")]
        Proxy --> API
        API --> PG
        API --> Redis
    end

    subgraph ResearchEnv["Offline / Worker Quant Environment"]
        Quant["Python 3.11 commodity_quant\nWalk-Forward Backtest & AI Regime Evaluation\n(Never on critical order-execution path)"]
    end

    subgraph ClientMachine["Customer Windows PC or Dedicated Windows VPS"]
        CAgent["Commodity Agent Service / Desktop UI\n• DPAPI Vault (*.dpapi)\n• SQLite WAL Journal (commodity_state.db)\n• Local Risk Guard & Reconciler"]
    end

    subgraph PartnerVenue["Approved Broker / MXV Member Infrastructure"]
        CQG["CQG WebAPI (wss://) or\nApproved MXV Member Gateway"]
    end

    CAgent -->|"Outbound HTTPS 443\nEd25519 Signed Poll/Heartbeat/Events"| Proxy
    CAgent -->|"Direct Customer-Authenticated TLS/WSS\n(Broker credentials never transit CloudHost)"| CQG
    Quant -.->|"Uploads signed evaluation reports"| Proxy
```

### Fail-Safe Disconnection & Failure Policy
- **Cloud SaaS Outage**: `Commodity Agent` switches to bounded offline grace (`<= 2 hours` from last Ed25519 lease `issuedAt`), **halts new trade entries once grace or policy TTL expires** (or immediately if configured `STRICT_ONLINE_ONLY`), **never force-closes open customer positions**, and buffers events in SQLite WAL `event_outbox` until reconnect.
- **Broker/CQG Disconnect**: Immediately pauses new signals, reconnects with exponential backoff + jitter, re-establishes `TradeSubscription`, and executes full **Open Orders + Fills + Positions Snapshot Reconciliation** before unfreezing execution.
- **Order Timeout / Network Ambiguity**: Marks order `UNKNOWN` (`reconciliation_required = true`) in both local SQLite WAL and Cloud `commodity_orders` — **zero blind retries**. Queries broker by `cl_order_id` / `external_order_id` and recent fills first.

---

## 4. Key Sequence Diagrams

### 4.1 Enrollment, Local Broker Credential Storage & Capital-Tier Policy Sync

```mermaid
sequenceDiagram
    actor User as Customer (MXV Account Owner)
    participant Web as Web Dashboard (fx-bot-web)
    participant Cloud as SaaS Backend (/api/v1/commodity*)
    participant Agent as Commodity Agent (Windows/VPS)
    participant Vault as Local DPAPI Vault
    participant Broker as Approved CQG / Member API

    User->>Web: Login, accept Commodity Risk Disclosure, activate Plan
    Agent->>Vault: Generate/load Device Ed25519 keypair (DPAPI encrypted)
    Agent->>Cloud: POST /api/v1/licenses/devices/activate (Ed25519 PoP)
    Cloud-->>Agent: deviceAccessToken (aud: commodity-agent) + Signed Lease
    User->>Agent: Enter CQG / Member API credentials locally on Windows/VPS
    Agent->>Vault: Encrypt broker credentials locally via Windows CryptProtectData
    Note over Agent,Cloud: Broker secret NEVER leaves customer machine!
    Agent->>Broker: Connect & authenticate (AccountsRequest + ContractMetadata)
    Broker-->>Agent: Account Snapshot (Equity, Margin, Currency) + Allowed Contracts
    Agent->>Cloud: POST /api/v1/commodity-agent/accounts/verify-ownership (Metadata & Equity only)
    Cloud->>Cloud: Classify Capital Tier (<200M Nano | 200-500M Micro/Mini | >500M Bespoke)
    Cloud-->>Agent: Ed25519-Signed Commodity Risk & Tier Policy (versioned)
```

### 4.2 Silver Signal -> Dual-Layer Risk Guard -> Idempotent Execution & Timeout Reconciliation

```mermaid
sequenceDiagram
    participant Feed as Broker Market Stream
    participant Strat as Silver Strategy & Read-Only Regime Filter
    participant Guard as Local Agent Risk Guard
    participant WAL as Local SQLite WAL Journal
    participant Broker as Approved CQG / Member API
    participant Cloud as SaaS Backend

    Feed->>Strat: NormalizedQuote / NormalizedBar (SI5COH27 or SILH27)
    Strat->>Guard: Candidate Signal (e.g. BUY Silver, SL=24 ticks, Regime=TREND)
    Guard->>Guard: 1. Verify Kill-Switch == FALSE & Ed25519 Lease/Policy Signature valid
    Guard->>Guard: 2. Check Feed Freshness (provider_ts vs UTC, no stale quote)
    Guard->>Guard: 3. Check Session Open & Now < MXV Mandatory Pre-FND Cutoff
    Guard->>Guard: 4. Enforce Capital Tier (<200M -> SI5CO only; 200-500M -> Down-shift SIL to SI5CO if margin > cap; >500M -> verify signed Bespoke Profile)
    Guard->>Guard: 5. Check Live Margin (MXV 120% buffer), Daily Loss, Max DD, Price Band & No UNKNOWN intent on symbol
    Guard->>WAL: Persist OrderIntent (status=SUBMITTING, cl_order_id <= 64B, idempotency_key)
    WAL-->>Guard: Durable fsync OK
    Guard->>Broker: Place Order (cl_order_id, integer qty_lots)
    alt Clean Ack & Fill
        Broker-->>Guard: OrderStatus=ACKNOWLEDGED -> TransactionStatus=FILLED
        Guard->>WAL: Update status=FILLED, external_order_id, fill_price, fee
        Guard->>Cloud: Sync normalized order + fill + account snapshot
    else Network Timeout / Ambiguous Response
        Broker--xGuard: Timeout (No Ack)
        Guard->>WAL: Latch status=UNKNOWN (Block new orders on symbol; NO automatic retry!)
        Guard->>Broker: Reconnect & query TradeSubscription (Open Orders + Fills by cl_order_id)
        Broker-->>Guard: Authoritative Broker State (Found Working/Filled OR Confirmed Absent)
        Guard->>WAL: Resolve UNKNOWN -> ACKNOWLEDGED/FILLED or REJECTED
        Guard->>Cloud: Report reconciled terminal state + audit event
    end
```

---

## 5. How FX/MT5 and Commodity Remain 100% Isolated

1. **Repository Module Layout Adapted to Actual Workspace (`D:\MT5_Auto_Trader`)**:
   - **DO NOT move or rename any existing root FX file** (`mt5_engine.py`, `indicators.py`, `ai_learner.py`, `backtest_engine.py`, `news_filter.py`, `config.py`, `gui_app.py`, `agent/*.py`) or any existing `backend/src/modules/{mt5,trading,agent_gateway}` file!
   - Place all new Commodity code into dedicated, non-overlapping directories inside the existing ecosystem (no new repo fragmentation until/unless explicitly approved after `TASK 01`):
     ```text
     D:\MT5_Auto_Trader\
       backend\
         src\
           db\
             schema\
               commodity.ts                 # NEW additive Commodity Drizzle tables
             migrations\
               0003_commodity_domain_additive.sql
               0004_commodity_rls_and_triggers.sql
           modules\
             commodity\                     # NEW Web API (/api/v1/commodity/*)
               instruments\
               accounts\
               risk_tiers\                  # <200M / 200-500M / >500M Bespoke policy engine
               orders_positions\
               backtests_ai\
             commodity_agent_gateway\       # NEW Agent API (/api/v1/commodity-agent/*)
         tests\
           commodity_*.test.ts              # NEW Commodity unit/integration/RLS suites
       commodity_agent\                     # NEW Python Customer-Side Commodity Agent
         app\
           connectors\
             base\
             paper\
             cqg\
             member_gateway\
           execution\
           risk\                            # Capital-tier, MXV margin, FND, stale-data guards
           sync\
           security\                        # DPAPI vault + Ed25519 lease/policy verifier
           monitoring\
         installer\
       commodity_quant\                     # NEW Python Silver Strategy, Backtester & AI Regime Engine
         market_data\
         features\
         strategies\
           silver_baseline\                 # Silver Nano (SI5CO) & Micro (SIL) baseline strategy
         backtesting\
         ai\
       tests\
         commodity\                         # NEW Python Commodity risk, backtest & reconciliation tests
       docs\
         COMMODITY\                         # TASK 00 -> TASK 09 specifications & reports

     C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web\
       src\
         commodity\                         # NEW feature-flagged React 19 Commodity & Silver UI
     ```
2. **Runtime Feature Flag & Fault Isolation**:
   - `COMMODITY_DOMAIN_ENABLED=false` (default OFF) gates mounting `/api/v1/commodity*` in `backend/src/app.ts` and hides the Commodity tab in `fx-bot-web`.
   - Separate Windows process & separate local SQLite/DPAPI files (`commodity_vault.dpapi`, `commodity_state.db`) ensure a crash, restart, or update of Commodity Agent cannot touch a running MT5 terminal or `agent_state.db`.
