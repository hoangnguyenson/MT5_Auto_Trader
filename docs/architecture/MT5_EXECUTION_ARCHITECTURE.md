# MT5 EXECUTION MODEL COMPARISON & ARCHITECTURE (`MT5_EXECUTION_ARCHITECTURE.md`)

- **Document ID**: `ARCH-03A`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Master Rule Phase 1 Comparison)
- **Date**: `2026-12-11`

---

## 1. Mandatory Evaluation of Deployment Models

Before locking the MT5 execution topology, two candidate models were evaluated against the audited `d:\MT5_Auto_Trader` codebase:

- **Model A — Centralized Cloud Execution**: SaaS operator rents dedicated Windows Server VPS clusters, hosts one isolated `terminal64.exe` + Python worker per customer MT5 account, and stores encrypted customer MT5 master trading passwords in the cloud.
- **Model B — Customer-Side Execution Agent**: Customer runs the official MT5 terminal and the Windows Execution Agent (`ApexSniperVIP.exe`) on their own Windows PC or Windows VPS; Agent initiates outbound HTTPS connections to the SaaS Cloud Backend; Cloud never stores MT5 trading passwords.

| Criterion | Model A: Centralized Cloud Windows VPS | Model B: Customer-Side Execution Agent (SELECTED) |
|---|---|---|
| **Security & Credential Blast Radius** | **Very High Risk**: Cloud must store & decrypt live trading-enabled MT5 master passwords for every customer. A single cloud breach threatens all customer brokerage accounts simultaneously. | **Superior Isolation**: MT5 master passwords stay exclusively inside the customer's local official MT5 terminal. A cloud database breach exposes **zero** MT5 trading credentials. |
| **Scalability** | **Poor (Linear Windows Licensing Cost)**: Each `terminal64.exe` + Python process consumes `~350–600 MB` RAM and GUI session handles; scaling to `1,000` users requires dozens of expensive Windows Server instances and complex GUI session orchestration. | **Near-Infinite Cloud Scalability**: Cloud handles only lightweight JSON heartbeats, license leases, and job state (`<2 KB` payloads). `10,000` customers run on 2–4 small Linux API containers. |
| **Infrastructure Cost** | `~$3–$8 / active MT5 account / month` in dedicated Windows VPS compute paid by the SaaS vendor, eroding subscription margins on `$50/mo` BASIC plans. | **`~$0.02–$0.08 / customer / month`** cloud marginal cost; heavy LightGBM 280-tree + PyTorch 18D compute runs on customer hardware. |
| **MT5 & Prop Firm Compatibility** | **Critical Prop Firm Ban Risk**: FTMO, The5ers, FundedNext, FundingPips, and E8 strictly monitor IP geolocation & shared datacenter subnets. Running multiple customers on vendor-owned VPS subnets triggers "shared IP / copy-trading / account management" disqualifications! | **100% Prop Firm Compliant**: Trades originate from the customer's own residential IP or personal dedicated Windows VPS. |
| **Compatibility with Existing Tool** | Requires rewriting `gui_app.py` (PySide6 desktop UI) into a headless multi-container Windows orchestration fleet. | **100% Compatible**: Preserves the existing 4-tab PySide6 desktop application, `.NET` `1.58 MB` online installer, local backtester, and local `MetaTrader5` C-extension IPC. |
| **Reliability** | Vendor controls uptime, but single Windows host crash impacts 20–50 customers at once. | Depends on customer PC/VPS uptime (mitigated by VPS recommendation for 24/5 live trading, auto-reconnect, and broker-side SL/TP orders attached at order entry). |
| **Regulatory Posture** | Storing trading passwords + executing trades from vendor servers closely resembles regulated **Discretionary Account Management / CTA / Managed Account** activity in many jurisdictions. | Clean **Non-Custodial Software Licensing (SaaS)** model: customer installs software and controls their own terminal and credentials. |

---

## 2. Confirmed Decision (`ADR-002`)

**Model B — Customer-Side Execution Agent** is selected and confirmed:
1. Customers run `terminal64.exe` and the Execution Agent on their own Windows 10/11 64-bit PC or personal Windows VPS.
2. All Agent-to-Cloud communication is **strictly outbound HTTPS (TLS 1.3)** on port `443`.
3. Customers **never** open inbound firewall ports, and `terminal64.exe` is **never** exposed to the Internet.
4. Every market order submitted by `mt5_engine.py` attaches **broker-native server-side `sl` and `tp` prices** inside the atomic `TRADE_ACTION_DEAL` request (`mt5_engine.py:1168-1169`), guaranteeing downside protection at the broker server even if the customer's PC loses power or Internet.
