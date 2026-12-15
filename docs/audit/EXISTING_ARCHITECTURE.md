# EXISTING ARCHITECTURE (`EXISTING_ARCHITECTURE.md`)

- **Document ID**: `AUDIT-02`
- **Task**: `TASK 01 — Existing Project Audit` (Phase 0)
- **Date**: `2026-12-11`

---

## 1. High-Level Topology of the Current System

The existing product operates as a **hybrid Desktop + Serverless Web prototype** split across two local directories:

```mermaid
flowchart TB
    subgraph CustomerWin["Customer Windows 10/11 PC or Windows VPS (User Session)"]
        Installer["Setup_Apex_Sniper_VIP.exe (.NET 4.x Web Installer)\nInstalls Python 3.11.9 Embed + AI Wheels"]
        Launcher["ApexSniperVIP.exe (.NET Launcher)\nSets OMP/MKL=1 & Spawns pythonw.exe"]
        subgraph PyApp["Python Desktop App (d:\\MT5_Auto_Trader)"]
            GUI["gui_app.py (PySide6 4-Tab Window)\n+ onboarding_tour.py + login_dialog.py"]
            AuthMgr["auth_license.py\nAuthAndServerSyncManager + RFC8032 Ed25519"]
            LiveWorker["LiveScanWorker (QThread, 5s cycle)"]
            BTWorker["BacktestWorker (QThread)"]
            Engine["mt5_engine.py (MT5TradingEngine)\nSerialized by MT5_IPC_LOCK (RLock)"]
            AIBrain["ai_learner.py (LightGBM 280T + PyTorch 18D)\n+ indicators.py + news_filter.py"]
            LocalFiles[("Local Flat Files\nbot_config.json\nauth_session.json\naccount_hwm_state.json\nai_memory.json / .pt / .txt\nlive_trading_audit.log")]
        end
        MT5Term["Official MetaTrader 5 Terminal\n(terminal64.exe - Logged in by Customer)"]
    end

    subgraph ExternalFeeds["Public Market & OAuth Feeds"]
        Yahoo["Yahoo Finance API\n(query1.finance.yahoo.com)"]
        FFNews["FairEconomy / ForexFactory JSON\n(nfs.faireconomy.media)"]
        GoogleOAuth["Google OAuth 2.0 & Gmail SMTP:465\n(accounts.google.com / smtp.gmail.com)"]
        BrokerSrv["Broker / Prop Firm MT5 Trade Server\n(Exness, FTMO, The5ers, FundedNext...)"]
    end

    subgraph VercelCloud["Vercel Serverless Deployment (aura-fx-pro.vercel.app)"]
        ReactSPA["React 19 + Vite 6 SPA (Static CDN)\nLandingPage / DashboardPage / AuthModal"]
        ExpressFn["Express 4 Serverless Function (api/index.func)\nserver/app.ts + server/db.ts + server/mail_oauth.ts"]
        TmpJson[("Ephemeral /tmp/aurafx-data/\ndb.json + ed25519_keys.json\n+ In-Memory OTP/Handoff Maps")]
    end

    Installer --> Launcher --> GUI
    GUI --> LiveWorker --> Engine
    GUI --> BTWorker --> AIBrain
    Engine --> AIBrain
    Engine <-->|"Python MetaTrader5 C-Extension IPC"| MT5Term
    MT5Term <-->|"Broker Proprietary Protocol"| BrokerSrv
    GUI <--> LocalFiles
    AuthMgr <--> LocalFiles
    AIBrain <--> LocalFiles
    BTWorker -->|"HTTPS GET"| Yahoo
    AIBrain -->|"HTTPS GET (4h cache)"| FFNews
    AuthMgr <-->|"Outbound HTTPS REST\n/api/v1/auth/* & /api/v1/bot/app-ping"| ExpressFn
    ReactSPA <-->|"HTTPS JSON Bearer Token"| ExpressFn
    ExpressFn <--> TmpJson
    ExpressFn <-->|"OAuth Token Verify & SMTP TLS"| GoogleOAuth
```

---

## 2. Desktop Application Architecture (`d:\MT5_Auto_Trader`)

### 2.1 Process & Threading Model

To prevent GUI freezes on 2-core / 4 GB RAM Windows VPS instances, the desktop client uses a strict **multi-threaded Qt worker model** with single-threaded native math libraries:

1. **Main Thread (`main.py` -> `MT5AutoTraderWindow` in `gui_app.py`)**:
   - Sets `OMP_NUM_THREADS=1`, `MKL_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1`, `NUMEXPR_NUM_THREADS=1`, `OMP_WAIT_POLICY=PASSIVE` before importing `numpy`, `lightgbm`, or `torch` (`main.py:6-15`, `ai_learner.py:4-13`).
   - Acquires Win32 named mutex `Local\MT5_AI_QUANT_AUTO_TRADER_SINGLE_INSTANCE` (`main.py:61, 91-107`).
   - Detects low-spec / RDP sessions via `os.cpu_count() <= 4`, `GlobalMemoryStatusEx <= 6.2 GB`, or `GetSystemMetrics(SM_REMOTESESSION)` (`gui_app.py:70-115`) and slows UI heartbeat timers accordingly (`2000ms` vs `1000ms`).
2. **`LiveScanWorker(QThread)` (`gui_app.py:118-195`)**:
   - Triggered every `config.scan_interval_sec` (`5s` default) on a non-overlapping guard (if a previous scan is still running, the next tick yields).
   - Executes `ensure_connected()` -> `get_account_summary()` -> `manage_open_positions()` -> `scan_and_trade()`, then emits a single `finished_signal(dict)` back to the Qt main thread.
3. **`BacktestWorker(QThread)` (`gui_app.py:197-230`)**:
   - Runs `SINGLE` backtest, 7-strategy `TOURNAMENT`, or `MULTI_HORIZON` progressive LightGBM + PyTorch training off the UI thread.
4. **Authentication & License Workers (`login_dialog.py:30-210`)**:
   - `AuthRequestWorker`, `EmailOtpSendWorker`, `DesktopBrowserHandoffWorker`, `AffiliateConvertWorker`, and `ServerPingWorker` run all `requests` HTTP calls asynchronously so network timeouts never freeze live MT5 position management.
5. **Global IPC Serialization (`config.py:9`, `mt5_engine.py:85-91`)**:
   - Because the official `MetaTrader5` Python C-extension uses a single global named pipe per Python process and is not thread-safe across concurrent `LiveScanWorker` and `BacktestWorker` calls, every IPC method is wrapped with `@_mt5_ipc_serialized` (`with MT5_IPC_LOCK:`).

### 2.2 Local State & Persistence Files (Desktop Directory)

All desktop files are currently stored directly beside `main.py` / `ApexSniperVIP.exe` (`%LOCALAPPDATA%\Programs\ApexSniperVIP` when installed):

| File | Format | Contents | Security / Architectural Note |
|---|---|---|---|
| `bot_config.json` | JSON | Serialized `BotConfig` dataclass (symbols, risk %, Prop Firm rules, `mt5_login`, `mt5_password`, `mt5_server`). | **Plaintext**; `mt5_password` is unencrypted if filled by user. |
| `auth_session.json` | JSON | `server_url`, `token` (Bearer JWT), `user`, `subscription`, `server_ed25519_pub_pem`, `device_trial_anchor_iso`, `local_accounts`. | **Plaintext & user-editable**; stores raw bearer token and cached subscription JSON. |
| `account_hwm_state.json` | JSON | Per-MT5-login High-Water Mark (`peaks[login]`) and `last_login`. | Used for Prop Firm Trailing Drawdown & equity drawdown brake persistence across restarts. |
| `ai_lgbm_model.txt` | Text | LightGBM 280-tree trained booster (`~960 KB`). | Shipped pre-trained in installer; updated locally during training. |
| `ai_pytorch_net.pt` | PyTorch | `QuantSelfAttentionNet` weights (`~53 KB`). | Loaded via `torch.load` in `ai_learner.py`. |
| `ai_memory.json` | JSON | Empirical pattern winrates, `learned_mt5_tickets`, `loss_autopsy_journal`, `symbol_next_tactics` (`~3.07 MB` in dev; sanitized in installer). | Reloaded only when `mtime` changes (`mt5_engine.py:3621`). |
| `market_cache.pkl` | Python Pickle | Cached multi-timeframe OHLCV DataFrames (`~99.5 MB` in dev; excluded from installer). | `pickle.load` used locally (`backtest_engine.py:4`). |
| `news_calendar_cache.json` | JSON | Cached weekly ForexFactory high-impact events (`4h` TTL). | Refreshed asynchronously via `urllib.request`. |
| `live_trading_audit.log` | Text | Rolling human-readable trading & signal log (`<= 1.5 MB`, truncated to last 1,500 lines). | Not structured JSON; not synced to cloud audit trail. |

### 2.3 Windows Installer & Packaging Architecture (`installer_builder/`)

- `package_installer.py` compiles three 64-bit `.NET Framework 4.0` executables via `C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe` with `app.manifest` (`requestedExecutionLevel level="asInvoker"`, zero UAC prompt):
  1. `ApexSniperVIP.exe` (`Launcher.cs`) — sets DPI awareness, isolated `PYTHONPATH` / `PYTHONNOUSERSITE=1`, `OMP_NUM_THREADS=1`, and launches `runtime\pythonw.exe main.py`.
  2. `Uninstall_Apex_Sniper_VIP.exe` (`Uninstaller.cs`) — removes shortcuts, registry uninstall entry under `HKCU`, and installation files.
  3. `Setup_Apex_Sniper_VIP.exe` (`SetupWizard.cs`, `1.58 MB`) — embeds `ApexPayload.zip` (11 `.py` files + sanitized `bot_config.json` + sanitized AI weights + 6 VC++/OpenMP DLLs) as a standard `.NET` manifest resource, then downloads `python-3.11.9-embed-amd64.zip` from `python.org`, `get-pip.py` from `bootstrap.pypa.io`, and installs `requirements.txt` wheels online into `%LOCALAPPDATA%\Programs\ApexSniperVIP\runtime`.

---

## 3. Companion Web Application Architecture (`fx-bot-web`)

### 3.1 Frontend Architecture (`src/`)

- **Framework**: React `19.0.0` + React Router `7.2.0` + TailwindCSS `4.0.9` + Lucide icons, built by Vite `6.2.0`.
- **Routes (`src/App.tsx:17-25`)**:
  - `/` (`LandingPage.tsx`): Hero section, synthetic master account equity curve (`/api/v1/showcase/master-stats`), AI 18D & Prop Firm feature cards, pricing tiers (`FREE`, `BASIC 1/3/6/12M`, `PRO 1/3/6/12M`), `.EXE` installer download CTA, FAQ.
  - `/dashboard` (`DashboardPage.tsx`): Single monolithic page (`88.2 KB`) rendering customer tabs (Overview, MT5 License Bindings, Deposit Wallet & Plan Upgrade, 15% Affiliate Time-Extension, Profile) plus an Admin tab rendered conditionally on `user.role === 'ADMIN'`.
  - `/auth/google-start`, `/auth/google-callback`, `/auth/approve-key` (`GoogleAuthFlowPage.tsx`): Handles Google OAuth 2.0 implicit fragment callback (`#access_token=...`), 1-click magic email key approval (`?mk=...`), and desktop handoff completion.

### 3.2 Backend API Catalog (`server/app.ts` — All 27 Endpoints)

| # | Method & Path | Lines | Auth Check | Current Behavior & Audit Notes |
|---:|---|---|---|---|
| 1 | `GET /api/v1/plans` | 252–259 | Public | Returns hardcoded `PLANS` array (USD prices) + static `fxRateVndPerUsd` (`25,850`). |
| 2 | `GET /api/v1/showcase/master-stats` | 261–263 | Public | Returns **deterministic synthetic** equity curve (`$10,000 -> $24,860`) labeled `"Verified"` (`db.ts:463-595`). |
| 3 | `GET /api/v1/bot/installer-info` | 289–313 | Public | Returns metadata for `Setup_Apex_Sniper_VIP.exe` (checks hardcoded `d:\MT5_Auto_Trader\...` first!). |
| 4 | `GET /api/v1/bot/download-installer` | 315–327 | Public | Streams local `.exe` or `302` redirects to `/Setup_Apex_Sniper_VIP.exe`. |
| 5 | `POST /api/v1/auth/register` | 341–397 | Public | Creates user with `sha256("aurafx_salt_"+pw)`, grants 7-day `FREE` trial (or reuses HWID trial expiry), returns 365-day HMAC token. |
| 6 | `POST /api/v1/auth/login` | 399–457 | Public | Verifies password if email exists; **auto-creates new account + 7-day trial** if email does not exist! |
| 7 | `GET /api/v1/auth/providers-config` | 582–592 | Public | Exposes `googleClientId`, `googleConfigured`, `realMailConfigured`, `mailProvider`. |
| 8 | `GET /api/v1/auth/google/start` | 594–621 | Public | Redirects to Google OAuth 2.0 (`response_type=token` implicit grant) with unsigned JSON `state`. |
| 9 | `POST /api/v1/auth/email-otp/request` | 623–651 | Public | Generates 6-digit `AURA-XXXXXX` OTP & magic link in RAM `Map`, sends via Gmail SMTP:465 or Resend. |
| 10 | `POST /api/v1/auth/email-otp/verify` | 653–704 | Public | Verifies OTP from RAM `Map` (5-attempt cap), creates/updates user (can reset password), returns JWT. |
| 11 | `POST /api/v1/auth/approve-magic-key` | 706–742 | Public | Consumes `mk_*` magic token from RAM `Map`, logs user in & completes desktop handoff. |
| 12 | `POST /api/v1/auth/google` | 744–803 | Public | Validates Google `accessToken` or `idToken` via Google HTTP endpoints, auto-creates/logs in user. |
| 13 | `POST /api/v1/auth/desktop-handoff/start` | 805–822 | Public | Creates 10-minute `dsk_*` handoff session in RAM `Map`. |
| 14 | `POST /api/v1/auth/local-quick-setup` | 824–876 | **Broken** | Checks `req.headers.host.startsWith('localhost')` — **spoofable Host header bypasses Admin check** and overwrites OAuth/SMTP settings! |
| 15 | `POST /api/v1/auth/desktop-handoff/complete` | 878–898 | Bearer JWT | Binds logged-in web user to a pending `dsk_*` desktop handoff code. |
| 16 | `GET /api/v1/auth/desktop-handoff/poll/:code` | 900–943 | Code in URL | Returns `COMPLETED` + full 365-day user JWT when desktop polls `dsk_*` code. |
| 17 | `GET /api/v1/auth/me` | 1029–1069 | Bearer JWT | Re-hydrates user from JWT if `/tmp/db.json` was wiped; returns profile, sub, MT5 bindings, F1 list, refreshed JWT. |
| 18 | `POST /api/v1/wallet/sepay/create-qr` | 1074–1104 | Bearer JWT | Creates `PENDING` VietQR order using static `img.vietqr.io` URL (`MB Bank 888866669999`) — **no SePay webhook exists**. |
| 19 | `POST /api/v1/wallet/usdt/create-order` | 1106–1136 | Bearer JWT | Creates `PENDING` USDT BEP-20 order (`amount + random milli`) — **no on-chain verifier or webhook exists**. |
| 20 | `POST /api/v1/wallet/confirm-demo-deposit` | 1138–1177 | Bearer JWT | **CRITICAL VULNERABILITY**: Immediately marks any `PENDING` deposit `COMPLETED` and credits `user.usdBalance` without payment proof! |
| 21 | `POST /api/v1/subscriptions/purchase` | 1182–1264 | Bearer JWT | Deducts `commissionBalance` + `usdBalance`, activates plan (`B1..P12`), credits 15% commission to referrer. Fixed-duration only (no recurring billing engine). |
| 22 | `POST /api/v1/vouchers/redeem` | 1269–1322 | Bearer JWT | Redeems seeded `WELCOME10` (`+$10`) / `EXNESSIB25` (`+$25 + 7d`) vouchers into `usdBalance` / `expiresAt`. |
| 23 | `POST /api/v1/licenses/bind-mt5` | 1327–1405 | Bearer JWT | Binds 5–14 digit `mt5Login` to user subject to tier `maxRealAccounts` / `maxDemoAccounts`. |
| 24 | `POST /api/v1/licenses/unbind-mt5` | 1407–1432 | Bearer JWT | Unbinds MT5 login, increments `rebindCountThisMonth` (counter is never reset monthly!). |
| 25 | `POST /api/v1/licenses/reset-hwid` | 1434–1452 | Bearer JWT | Clears `binding.hwidHash = null` without rate limit or cooldown. |
| 26 | `POST /api/v1/bot/app-ping` & `/api/v1/bot/verify` | 1457–1748 | JWT or `licenseKey` | Syncs server clock & subscription expiry, auto-binds/updates MT5 telemetry & `openPositions`, signs response with Ed25519 private key. |
| 27 | `POST /api/v1/affiliate/extend-time`, `/convert`, `/withdraw`, `/profile/update`, & `/api/v1/admin/*` | 1753–2071 | Bearer JWT (`ADMIN` for `/admin/*`) | Converts 15% affiliate balance into subscription seconds or wallet credit (blocks cash withdrawal at `/withdraw`), plus unaudited admin mutations. |

---

## 4. Key Data Flow & Architectural Mismatches Against Target SaaS Model

1. **No Remotely Orchestrated Trading Job Protocol Yet**:
   - Currently, the customer starts/stops `Auto Trade` locally inside the PySide6 desktop window (`gui_app.py`), and the desktop app pushes telemetry (`mt5Summary`, `openPositions`) one-way during `/api/v1/bot/app-ping` (`auth_license.py:1343-1356`). The web dashboard cannot dispatch authenticated `START_TRADING`, `STOP_TRADING`, `UPDATE_CONFIG`, or `EMERGENCY_KILL_SWITCH` jobs to the customer's Windows Agent.
2. **Broken Serverless Persistence Model**:
   - Running stateful JSON storage + in-memory OTP/handoff maps + auto-regenerated Ed25519 keys inside a stateless Vercel Serverless Function causes state amnesia across requests and forced the prototype into dangerous anti-patterns (embedding mutable balances/subscriptions inside 365-day JWTs and trusting JWT claims to reconstruct missing database rows).
3. **Zero Payment Provider Webhooks & Dual-Market Billing Engine**:
   - Prices are hardcoded in USD floats (`priceUsd`), converted via a static constant (`25,850`), with zero webhook verification, zero idempotency tables, and no recurring vs. fixed-duration subscription state machine.
