# PHASE 0 — EXISTING PROJECT AUDIT (`PROJECT_AUDIT.md`)

- **Document ID**: `AUDIT-01`
- **Task**: `TASK 01 — Existing Project Audit` (Phase 0, Read-Only Codebase Inspection)
- **Date**: `2026-12-11`
- **Repositories Audited**:
  1. **Desktop Trading Application & Installer**: `d:\MT5_Auto_Trader` (Python 3.11 + PySide6 + MetaTrader5 C-Extension + LightGBM + PyTorch + `.NET Framework 4.x` WinForms Web Installer)
  2. **Companion SaaS Web Application**: `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web` (React 19 + Vite 6 + TailwindCSS 4 + Express 4 TypeScript API, deployed to Vercel at `https://aura-fx-pro.vercel.app`)
- **Production Source Code Modified**: **NONE (`0` files modified)**

---

## 1. Executive Summary

The existing product consists of **two functional, actively integrated codebases** built during rapid prototyping:

1. **APEX SNIPER VIP Desktop Client (`d:\MT5_Auto_Trader`)** — A feature-rich Windows 64-bit automated trading desktop application (`~19,600+` lines of Python & C# across 15 source files). Its core quantitative engine (`mt5_engine.py`, `indicators.py`, `ai_learner.py`, `backtest_engine.py`, `news_filter.py`, `config.py`) is **domain-mature**: it connects locally to any installed MetaTrader 5 (`terminal64.exe`) instance via the official `MetaTrader5` Python IPC library, auto-detects Prop Firms (FTMO, The5ers, FundedNext, FundingPips, E8 Markets, Alpha Capital, Maven/Instant firms) vs. Personal Brokers (Exness, IC Markets, Pepperstone, etc.), enforces multi-layer drawdown brakes, runs an 18-feature dual-brain AI filter (`LightGBM` 280 trees + `PyTorch` Self-Attention network), and ships as a `~1.58 MB` user-space `.NET` online installer (`Setup_Apex_Sniper_VIP.exe`).
2. **AURA FX Web Portal & License API (`fx-bot-web`)** — A React 19 + Express 4 TypeScript web portal (`~7,200+` lines of TypeScript/TSX) providing landing pages, pricing tables, email/password + Email Key OTP + Google OAuth 2.0 login, desktop browser auth handoff, MT5 login/HWID binding, Ed25519-signed license ping responses (`/api/v1/bot/app-ping` & `/api/v1/bot/verify`), 15% affiliate time-extension credits, and a basic admin tab.

### Readiness Verdict

> **NOT PRODUCTION-READY FOR COMMERCIAL LAUNCH.**
> While the local Python trading strategy, AI 18D inference engine, Prop Firm risk profiles, and Windows installer UX are strong assets that **must be preserved**, the commercial SaaS control plane (`fx-bot-web` + `auth_license.py`) is currently a **prototype** with **7 CRITICAL** and **9 HIGH** security, data-persistence, billing, and order-execution idempotency gaps that would cause immediate financial loss, data loss, and license bypass if opened to paying customers.

### Confirmed Strategic Baseline Locked with Product Owner

Before executing this clean audit restart, the following three foundational constraints were explicitly confirmed:
1. **Clean Sequential Gate Discipline**: Execute `TASK 01 -> Review -> TASK 02 -> Review -> TASK 03 (verified on real PostgreSQL 16 TCP) -> ... -> TASK 14`.
2. **Workspace & Service Organization**: Keep the existing Python Trading Engine intact in `d:\MT5_Auto_Trader`, build the production SaaS Backend cleanly under `d:\MT5_Auto_Trader\backend\`, and connect the existing `fx-bot-web` frontend to it without destructively rewriting working UI flows.
3. **Clean Production Identity Baseline**: Initialize the production PostgreSQL database cleanly with **100% native Argon2id** credentials (retiring legacy prototype `db.json` test/demo accounts that used static-salted SHA-256).
4. **Confirmed Business Rules**:
   - **MT5 Execution Model**: Customer-Side Execution on customer Windows PC/VPS (outbound HTTPS only; cloud never hosts customer MT5 terminals and never stores MT5 trading passwords).
   - **Payment Markets & Billing Models**: Vietnam (`VND`) + International (`USD`); both **Recurring Subscriptions** (`1, 3, 6, 12` months with explicit consent) and **Fixed-Duration Prepaid Packages** (`1, 3, 6, 12` months, never auto-renewing).
   - **Affiliate Commission Policy**: 15% referral reward is **strictly for extending Tool usage duration** (no cash/USDT withdrawal).

---

## 2. Complete Source Inventory

### 2.1 Desktop Trading Tool (`d:\MT5_Auto_Trader`)

| File | Size | Lines | Role & Verified Responsibilities |
|---|---:|---:|---|
| `main.py` | 6.4 KB | 189 | Process bootstrapper: clamps `OMP/MKL/OPENBLAS_NUM_THREADS=1` to prevent low-spec VPS CPU spinlocks, enforces Windows `CreateMutexW` single-instance lock, configures High-DPI PySide6 `QApplication`, loads saved auth state non-blockingly, opens `MT5AutoTraderWindow`. |
| `config.py` | 48.5 KB | 1,120 | Global `MT5_IPC_LOCK` (`threading.RLock`), 7 curated `STRATEGY_METHODS`, 19 `BACKTEST_HORIZONS` (1d–10y), 11 `PROP_FIRM_PROFILES` + auto-detection heuristics (`detect_broker_or_prop_firm`), 13 normalized `INSTRUMENT_CATALOG` specs, `BotConfig` dataclass (`bot_config.json`). |
| `mt5_engine.py` | 242.4 KB | 4,421 | `MT5TradingEngine`: MT5 IPC lifecycle, Win32 kernel snapshot process detector (`CreateToolhelp32Snapshot`), symbol suffix mapper (blocks `_x10`/`_x100` leveraged contracts), deposit/withdrawal (`DEAL_TYPE_BALANCE`) detector, 5-layer Prop Firm & personal drawdown guard, `ICT-B2` M1/S30 sniper entry compression, `execute_signal()`, 5-tier profit ratchet, loss autopsy & live deal learning sync. |
| `indicators.py` | 82.5 KB | ~1,750 | Pure NumPy/Pandas vectorized multi-timeframe technical indicators (`EMA`, `ATR`, `RSI`, `ADX/+DI/-DI`, `MACD`, `Bollinger`, `Donchian`, `VSA Money Flow`, Price Action patterns, `ICT-B2` FVG/DOL liquidity pools, confluence scorer). |
| `ai_learner.py` | 100.3 KB | 1,989 | `AISelfLearningEngine`: 18-dimensional feature extractor (`FEATURE_NAMES_18D`), LightGBM 280-tree GBDT + PyTorch `QuantSelfAttentionNet` dual-head (`win_logit`, `r_pred`) neural model, empirical regime memory (`ai_memory.json`), post-loss symbol tactical overrides. |
| `backtest_engine.py` | 155.5 KB | 3,142 | Multi-horizon compound backtester, 7-strategy tournament comparator, progressive multi-horizon AI trainer, MT5 historical candle fetcher with Yahoo Finance (`query1.finance.yahoo.com`) fallback and `market_cache.pkl` persistence. |
| `news_filter.py` | 19.5 KB | 445 | `NewsAndShockGuard`: 3-layer macro news shield — FairEconomy/ForexFactory weekly JSON feed (`nfs.faireconomy.media`), fixed UTC macro release windows, and `>2.5x ATR` candle whip-saw shock detector. |
| `auth_license.py` | 74.6 KB | 1,524 | `AuthAndServerSyncManager`: pure-Python RFC 8032 Ed25519 signature verifier, Windows `MachineGuid` HWID SHA-256 generator, login/register/Email-OTP/Google desktop handoff client, hourly/daily `/api/v1/bot/app-ping` sync, server clock offset compensation, 2-hour offline grace lease, UI feature-gate matrix (`GUEST`, `EXPIRED`, `TRIAL_7D`, `BASIC`, `PRO`), affiliate time-extension client. |
| `login_dialog.py` | 72.4 KB | 1,544 | Asynchronous `QThread` auth/OTP/Google-handoff/ping UI workers (`AuthRequestWorker`, `EmailOtpSendWorker`, `DesktopBrowserHandoffWorker`, `ServerPingWorker`, `AffiliateConvertWorker`) and in-app Tab 4 Account & Renewal panel. |
| `gui_app.py` | 246.1 KB | 4,600 | Main 4-tab PySide6 desktop GUI (`Backtest & AI`, `Live MT5 Trading`, `AI 18D Brain & Config`, `Account & Subscription`), low-spec/RDP machine detector, non-overlapping `LiveScanWorker` (5s) and `BacktestWorker`. |
| `onboarding_tour.py` | 18.5 KB | 444 | First-run interactive spotlight & tooltip tour highlighting AI 18D features (`ui_onboarding_state.json`). |
| `requirements.txt` | 0.2 KB | 8 | `PySide6-Essentials>=6.7.0`, `MetaTrader5>=5.0.45`, `lightgbm==4.5.0`, `torch>=2.2.0` (CPU index), `numpy>=1.26.0`, `pandas>=2.1.0`, `requests>=2.31.0`. |
| `installer_builder/*` | 78.4 KB | ~1,850 | `package_installer.py`, `SetupWizard.cs`, `Launcher.cs`, `Uninstaller.cs`, `pip_longpath_runner.py`, `app.manifest` (`asInvoker`). Compiles `Output_Installer\Setup_Apex_Sniper_VIP.exe` (`1.58 MB`). |

### 2.2 Companion SaaS Website (`C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web`)

| File | Size | Lines | Role & Verified Responsibilities |
|---|---:|---:|---|
| `server/app.ts` | 73.7 KB | 2,073 | Monolithic Express 4 API server implementing 27 HTTP endpoints across public plans/showcase, installer download, email/OTP/Google OAuth/desktop-handoff auth, VietQR/USDT wallet orders, demo deposit confirmation, plan purchase, vouchers, MT5 login/HWID binding, Ed25519 bot ping/verify, affiliate time-extension, and admin management. |
| `server/db.ts` | 21.0 KB | 703 | File-backed JSON persistence (`server/data/db.json` locally; `/tmp/aurafx-data/db.json` on Vercel/Lambda), `ed25519_keys.json` auto-generator, static-salted SHA-256 `hashPassword()`, hardcoded `PLANS` catalog (`FREE`, `B1..B12`, `P1..P12`), synthetic `buildMasterShowcase()`, default `admin@aurafx.vn` seed. |
| `server/mail_oauth.ts` | 18.0 KB | 518 | Raw TLS socket Gmail SMTP client (`smtp.gmail.com:465`), Resend HTTP API client, Google OAuth `userinfo`/`tokeninfo` verifier, in-memory `Map` stores (`otpStore`, `magicTokenIndex`, `handoffStore`). |
| `server/index.ts` | 0.5 KB | 16 | Local dev HTTP listener binding Express `app` on `PORT || 4000`. |
| `scripts/build-vercel.mjs` | 2.4 KB | 91 | Builds Vite SPA to `.vercel/output/static` and bundles `server/app.ts` via `esbuild` into `.vercel/output/functions/api/index.func/bundle.cjs` (Node.js 22 Serverless Function). |
| `src/App.tsx` & `src/context/AuthContext.tsx` | 10.3 KB | 316 | React Router v7 SPA shell and `AuthProvider` managing `localStorage['aurafx_token']`, auto-capturing `?ref=` affiliate code, polling `/api/v1/auth/me`. |
| `src/pages/LandingPage.tsx` | 47.7 KB | ~920 | Marketing homepage, synthetic live showcase equity curve, AI 18D & Prop Firm feature breakdown, pricing cards, `.EXE` download section. |
| `src/pages/DashboardPage.tsx` | 88.2 KB | ~1,680 | Customer & Admin SPA dashboard (Overview, MT5 License Bindings & VPS Reset, Deposit Wallet & Plan Upgrade, Affiliate 15% Time-Extension, Profile, and Admin tab when `user.role === 'ADMIN'`). |
| `src/pages/GoogleAuthFlowPage.tsx` & `src/components/AuthModal.tsx` | 51.5 KB | ~1,040 | Auth modal (Login / Register / Email OTP Key / Google OAuth redirect & callback / Desktop handoff completion). |
| `src/config/brand.ts` & `src/types.ts` | 4.1 KB | 177 | Hardcoded brand constants, static FX rate (`25,850 VND/USD`), bank account (`MB Bank`), static `USDT BEP-20` wallet address, and shared TypeScript interfaces. |

---

## 3. Focused Audit Answers (Mandatory Phase 0 Checklist)

### 3.A. MetaTrader 5 Integration & Execution Audit

1. **How does the application connect to MT5?**
   - Exclusively via the official **`MetaTrader5` (`>=5.0.45`) Python C-extension package** over local Windows Named-Pipe / IPC (`mt5_engine.py:38-42, 262-298`). It does **not** use an MQL5 Expert Advisor, socket bridge, or third-party cloud MetaApi.
   - All `mt5.*` calls across `LiveScanWorker`, `BacktestWorker`, and UI actions are serialized through a process-wide re-entrant lock `MT5_IPC_LOCK = threading.RLock()` (`config.py:9`, `@_mt5_ipc_serialized` at `mt5_engine.py:85-91`).
2. **Where does the MT5 terminal run?**
   - On the **customer's own Windows 10/11 64-bit PC or Windows VPS**, inside the same interactive logged-in Windows user session as `ApexSniperVIP.exe` / `pythonw.exe`.
3. **How are MT5 account credentials currently stored?**
   - **Default zero-password attachment**: When `mt5_login == 0` or `mt5_password == ""`, `mt5.initialize()` attaches directly to whatever MT5 terminal the user has already logged into on their desktop (`mt5_engine.py:272, 281`). The web backend (`fx-bot-web`) **never receives or stores MT5 passwords** — only `mt5Login`, `brokerServer`, and `accountMode` (`DEMO`/`REAL`).
   - **Critical local gap**: `BotConfig` (`config.py:721-723`) still defines `mt5_password: str = ""` and writes `asdict(self)` directly to `bot_config.json` in **plaintext** (`config.py:1099-1101`) if a user types their password into the config panel.
4. **How are trading commands transmitted?**
   - Directly from `MT5TradingEngine` to the local MT5 terminal via `mt5.order_send(request)`:
     - Market entries: `TRADE_ACTION_DEAL` in `execute_signal()` (`mt5_engine.py:1162-1187`).
     - Manual test trade: `send_test_order_mt5()` (`mt5_engine.py:1277-1291`).
     - Stop-Loss / Take-Profit modifications (Break-Even, 5-Tier Ratchet, Trailing, Dynamic TP expansion): `TRADE_ACTION_SLTP` in `_modify_position_sl()` (`mt5_engine.py:3567-3577`).
     - Emergency drawdown / target / weekend flatten: `TRADE_ACTION_DEAL` opposite market orders in `close_all_positions()` (`mt5_engine.py:3580-3609`).
5. **How does the system detect terminal disconnections?**
   - Every 5-second `LiveScanWorker` tick calls `ensure_connected()` (`mt5_engine.py:235-252`) and `get_account_summary()` (`mt5_engine.py:678-685`).
   - Before invoking `mt5.initialize()`, `_is_mt5_terminal_process_running()` (`mt5_engine.py:94-154`) performs a `<0.15ms` Win32 `CreateToolhelp32Snapshot` scan for `terminal64.exe` / `terminal.exe` so low-spec machines never freeze waiting on a dead IPC pipe. Reconnect attempts are throttled to once every `10.0s` (`mt5_engine.py:246`).
6. **How are duplicate orders prevented?**
   - Currently enforced by **four in-memory + live-position checks** inside `scan_and_trade()` (`mt5_engine.py:4138-4208, 4308`):
     1. Live open position count per symbol (`sym_open_count < config.max_trades_per_symbol`) and total account (`total_open < config.max_open_trades`).
     2. USD directional correlation cap (`max_usd_same_dir = 2`) and US Index correlation cap on small accounts.
     3. Per-candle lock `self.last_entry_candle_time[f"{canon_sym}_{sym_entry_tf}"] == latest_bar_time`.
     4. Per-symbol time cooldown `self.last_trade_time[sym]` (120s–900s, refreshed both on entry and on position close at `mt5_engine.py:2753-2755`).
   - **Gap**: `last_entry_candle_time` and `last_trade_time` live **only in Python RAM**. If the app crashes/restarts mid-candle after a fast TP/SL exit, the candle lock is lost. Nor is there a persistent local SQLite order-intent ledger with unique `client_order_id` idempotency keys.
7. **What happens when an order request times out or returns an uncertain status?**
   - **CRITICAL TRADING SAFETY GAP (`mt5_engine.py:1150-1188`)**: `execute_signal()` loops over `fill_candidates` (`[primary_fill, FOK, IOC, RETURN]`) and calls `mt5.order_send(request)` in a loop until `result.retcode == mt5.TRADE_RETCODE_DONE`. It only breaks early on `DONE` or repeated `10019 (NO_MONEY)`. If the first `mt5.order_send()` returns `None` (IPC timeout), `10012 (TRADE_RETCODE_TIMEOUT)`, `10031 (TRADE_RETCODE_CONNECTION)`, or `10008 (TRADE_RETCODE_PLACED)`, the loop immediately submits **a second `mt5.order_send()`** with the next filling mode **without** reconciling open positions or recent deals first!
   - Additionally, `close_all_positions()` (`mt5_engine.py:3583-3608`) iterates over **all** `mt5.positions_get()` without filtering by `pos.magic == self.config.magic_number` and ignores `mt5.order_send(req)` return codes.

### 3.B. Existing Website & Multi-User SaaS Audit

1. **How does the frontend communicate with the backend?**
   - Via JSON `fetch()` calls wrapped in `AuthContext.apiFetch()` (`src/context/AuthContext.tsx:122-145`), attaching `Authorization: Bearer <aurafx_token>` from `localStorage`. On Vercel, `/api/*` rewrites to the bundled Express serverless function (`vercel.json:4-7`, `scripts/build-vercel.mjs:71`).
2. **Is there already a user management system?**
   - Only a **prototype JSON-file user list** (`db.users` in `server/db.ts:85`). Registration and login are merged into an auto-register-on-login helper (`findOrCreateUserWith7DayTrial` in `server/app.ts:428-442, 463-564`), there is **no mandatory email verification before trial activation**, **no session table**, **no token revocation**, **no forgot-password link token flow** (only an in-memory OTP map that resets on serverless cold start), and **no brute-force lockout or rate limiting**.
3. **Are there existing admin functions?**
   - Basic prototype admin endpoints exist in `server/app.ts`:
     - `GET /api/v1/admin/auth-settings` & `POST /api/v1/admin/auth-settings` (`app.ts:945-1008`)
     - `POST /api/v1/admin/auth-settings/test-smtp` (`app.ts:1010-1027`)
     - `GET /api/v1/admin/overview` (`app.ts:1894-1915`)
     - `POST /api/v1/admin/users/:id/set-subscription` (`app.ts:1917-1989`)
     - `POST /api/v1/admin/vouchers` (`app.ts:1991-2026`)
     - `POST /api/v1/admin/withdrawals/:id/approve` (`app.ts:2028-2043` — dead legacy route contradicting the no-cash-withdrawal rule)
     - `POST /api/v1/admin/users/:id/adjust-balance` (`app.ts:2045-2071`)
   - **Critical flaws**: Zero `audit_logs` on admin actions, only two roles (`USER` | `ADMIN`, missing `SUPER_ADMIN`), a hardcoded `admin@aurafx.vn` / `admin123` account seeded on every `loadDb()`, and a broken `/api/v1/auth/local-quick-setup` endpoint (`app.ts:824-876`) that bypasses admin authentication when `req.headers.host` starts with `localhost`.
4. **Does the website safely support multiple concurrent users?**
   - **NO.** `loadDb()` and `saveDb()` read/write the entire database as a single JSON file (`fs.readFileSync` -> mutate in memory -> `fs.writeFileSync` + `fs.renameSync` in `server/db.ts:664-703`) with zero file locking or ACID transactions. On Vercel Serverless, `DATA_DIR` resolves to `os.tmpdir()/aurafx-data` (`server/db.ts:19-21`), which is **isolated per serverless container and wiped every few minutes on cold start**. To mask data loss, `getAuthUser()` (`server/app.ts:207-242`) re-creates missing users in `/tmp/db.json` directly from client-held JWT claims!

### 3.C. Existing Infrastructure & Deployment Audit

1. **Can the existing tool run in Docker?**
   - **Cloud SaaS Backend & Frontend (`backend/`, `fx-bot-web`)**: **YES** — Node.js/TypeScript + PostgreSQL + Redis are 100% Linux-containerizable.
   - **MT5 Desktop Execution Engine (`d:\MT5_Auto_Trader`)**: **NO** (not natively in Linux Docker) — `MetaTrader5>=5.0.45`, `PySide6` GUI, Win32 `ctypes.windll` process/mutex/DPI calls (`main.py:79-143`, `mt5_engine.py:99-152`), and `winreg` `MachineGuid` lookup (`auth_license.py:176-186`) are strictly **Windows x64 user-session dependencies** requiring an active local `terminal64.exe` instance.
2. **Does it require persistent processes and a dedicated MT5 terminal?**
   - **Yes, on the customer's Windows PC / Windows VPS**: Automated trading requires a persistent running process (`ApexSniperVIP.exe` -> `runtime\pythonw.exe main.py`) and an open, logged-in `terminal64.exe` with `Algo Trading` enabled inside the same interactive Windows session (running MT5 inside Session 0 as a headless Windows Service breaks MT5 GUI/IPC pipe visibility).

---

## 4. Component Classification for SaaS Transformation

| Component | Location | Audit Disposition | Rationale |
|---|---|---|---|
| Quantitative Indicators, 7 Strategies & Prop Firm Profiles | `indicators.py`, `config.py`, `news_filter.py` | **PRESERVE UNCHANGED** | Mature, domain-tested trading & Prop Firm protection logic (Master Rule #14). |
| AI 18D Dual-Brain Engine & Backtester | `ai_learner.py`, `backtest_engine.py` | **PRESERVE UNCHANGED** | Self-contained CPU-optimized LightGBM + PyTorch inference & progressive training. |
| MT5 Trading Execution Engine | `mt5_engine.py` | **WRAP & HARDEN (Phase 6 / Task 10)** | Preserve strategy signal & SL/TP logic; add persistent SQLite order-intent idempotency, uncertain-order reconciliation before retry, and `magic_number` scoping on emergency close. |
| Desktop Licensing & Cloud Sync Client | `auth_license.py`, `login_dialog.py` | **REFACTOR (Tasks 08–10)** | Disable `OFFLINE` bypass in production builds, pin server public key, replace static HWID-only trust with cryptographic device credentials + short-lived tokens, add job polling/reporting client. |
| Windows `.NET` Online Installer | `installer_builder/*` | **REUSE & HARDEN (Task 10)** | `1.58 MB` `asInvoker` installer works cleanly; add SHA-256 verification on downloaded Python/wheel artifacts and Authenticode code signing. |
| React 19 Marketing & Dashboard Frontend | `fx-bot-web/src/*` | **REUSE & CONNECT (Tasks 04–11)** | Clean responsive UI; rewire API calls to the new production `backend/` API, remove demo-deposit button & hardcoded bank/wallet constants, add real checkout & device/agent controls. |
| Prototype Express JSON Server | `fx-bot-web/server/*` | **REPLACE WITH `d:\MT5_Auto_Trader\backend\`** | File-backed `/tmp/db.json`, static-salt SHA-256, 365-day unrevocable HMAC tokens, and demo-deposit vulnerability cannot be safely patched in-place; build clean modular backend in `d:\MT5_Auto_Trader\backend\` backed by PostgreSQL 16. |
