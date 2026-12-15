# TASK 01 REPORT — EXISTING PROJECT AUDIT (`TASK_01_REPORT.md`)

- **Task**: `TASK 01 — Existing Project Audit` (Phase 0)
- **Date**: `2026-12-11`
- **Status**: `COMPLETED (READ-ONLY AUDIT — AWAITING REVIEW BEFORE TASK 02)`

---

## 1. Objective

Perform a complete, code-verified Phase 0 technical and security audit of the existing MT5 Automated Trading Desktop Tool (`d:\MT5_Auto_Trader`) and companion SaaS Web Portal (`C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web`) without modifying any production source code, establishing an accurate factual baseline for `TASK 02` (Target SaaS Architecture).

---

## 2. Files Inspected

### 2.1 Desktop Trading Engine & Windows Installer (`d:\MT5_Auto_Trader`)
- `main.py` (`189` lines) — Single-instance mutex, OpenMP/BLAS thread clamping, PySide6 High-DPI bootstrap.
- `config.py` (`1,120` lines) — `MT5_IPC_LOCK`, 7 trading strategies, 11 Prop Firm & broker profiles, 13 instrument specs, `BotConfig` serialization (`bot_config.json`).
- `mt5_engine.py` (`4,421` lines) — `MT5TradingEngine`, MT5 Python C-extension IPC, kernel process snapshot check, drawdown & Prop Firm guards, `ICT-B2` M1/S30 sniper logic, `execute_signal()`, `manage_open_positions()`, `close_all_positions()`, live deal sync & loss autopsy.
- `indicators.py` (`~1,750` lines) — Vectorized multi-timeframe indicators & confluence scoring.
- `ai_learner.py` (`1,989` lines) — 18D dual-brain LightGBM (280 trees) + PyTorch `QuantSelfAttentionNet`.
- `backtest_engine.py` (`3,142` lines) — Multi-horizon compound backtester, strategy tournament, Yahoo Finance / MT5 data cache (`market_cache.pkl`).
- `news_filter.py` (`445` lines) — 3-layer ForexFactory / macro window / `>2.5x ATR` candle shock shield.
- `auth_license.py` (`1,524` lines) — `AuthAndServerSyncManager`, pure-Python RFC 8032 Ed25519 signature verifier, Windows `MachineGuid` HWID hash, `/api/v1/bot/app-ping` client, offline fallback & UI feature-gate matrix.
- `login_dialog.py` (`1,544` lines) — `QThread` async login/register/OTP/Google-handoff/ping workers & Tab 4 UI.
- `gui_app.py` (`4,600` lines) — Main 4-tab PySide6 window, `LiveScanWorker` (5s), `BacktestWorker`, low-spec/RDP optimizations.
- `onboarding_tour.py` (`444` lines) — First-run spotlight onboarding overlay.
- `requirements.txt` (`8` lines) — Python runtime dependencies.
- `installer_builder/package_installer.py` (`310` lines), `SetupWizard.cs` (`1,226` lines), `Launcher.cs` (`106` lines), `Uninstaller.cs`, `pip_longpath_runner.py`, `app.manifest`.

### 2.2 Companion SaaS Web Application (`C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web`)
- `package.json`, `vercel.json`, `.env.example`, `scripts/build-vercel.mjs`.
- `server/app.ts` (`2,073` lines) — All 27 Express API routes.
- `server/db.ts` (`703` lines) — File-backed JSON store (`db.json` / `/tmp/aurafx-data/db.json`), Ed25519 key generator, `hashPassword()`, `PLANS` catalog, synthetic showcase, default `admin@aurafx.vn` seed.
- `server/mail_oauth.ts` (`518` lines) — Raw TLS SMTP client, Resend API client, Google OAuth verifier, in-memory `otpStore` & `handoffStore`.
- `src/types.ts`, `src/config/brand.ts`, `src/App.tsx`, `src/context/AuthContext.tsx` (`282` lines), `src/pages/LandingPage.tsx`, `src/pages/DashboardPage.tsx`, `src/pages/GoogleAuthFlowPage.tsx`, `src/components/AuthModal.tsx`.

*(Note: `.env.local` and `server/data/ed25519_keys.json` were verified by file metadata only; secret values were never printed or logged per Master Project Rule #5 & #12.)*

---

## 3. Files Created

1. `d:\MT5_Auto_Trader\docs\audit\PROJECT_AUDIT.md`
2. `d:\MT5_Auto_Trader\docs\audit\EXISTING_ARCHITECTURE.md`
3. `d:\MT5_Auto_Trader\docs\audit\SECURITY_GAP_ANALYSIS.md`
4. `d:\MT5_Auto_Trader\docs\audit\TECHNICAL_DEBT.md`
5. `d:\MT5_Auto_Trader\docs\project\PROGRESS.md`
6. `d:\MT5_Auto_Trader\docs\reports\TASK_01_REPORT.md`

---

## 4. Files Modified

- **None (`0` existing production files modified in either `d:\MT5_Auto_Trader` or `fx-bot-web`).**

---

## 5. Architecture Changes

- **None** (Phase 0 is strictly a read-only audit).

---

## 6. Database Changes

- **None** (Phase 0 is strictly a read-only audit).

---

## 7. Security Considerations & Key Audit Findings

27 security and compliance issues were identified and classified in `docs/audit/SECURITY_GAP_ANALYSIS.md`:
- **7 `CRITICAL`**:
  1. `SEC-CRIT-01`: Unverified self-service free money deposit endpoint (`POST /api/v1/wallet/confirm-demo-deposit` in `server/app.ts:1138-1177`).
  2. `SEC-CRIT-02`: Hardcoded JWT HMAC fallback secret (`'aurafx_hmac_secret_2026_pro'` in `server/app.ts:31`), 365-day unrevocable tokens, and serverless cold-start user/balance/role re-hydration from client JWT claims (`server/app.ts:207-242`).
  3. `SEC-CRIT-03`: Default `admin@aurafx.vn` / `admin123` `ADMIN` account auto-seeded on every `loadDb()` (`server/db.ts:602-628, 677-688`).
  4. `SEC-CRIT-04`: Unauthenticated `Host: localhost` header bypass on `POST /api/v1/auth/local-quick-setup` (`server/app.ts:824-876`) allowing OAuth/SMTP hijacking.
  5. `SEC-CRIT-05`: Ephemeral `/tmp` JSON database, ephemeral Ed25519 signing keys, and in-memory OTP/handoff maps on Vercel Serverless (`server/db.ts:16-23`, `server/mail_oauth.ts:37-39`).
  6. `SEC-CRIT-06`: Desktop offline license bypass (`REQUIRE_ONLINE_SERVER_ONLY = False`), unpinned TOFU Ed25519 public key, and editable plaintext `auth_session.json` (`auth_license.py:24-25, 454-475`).
  7. `SEC-CRIT-07`: Fast static-salted SHA-256 password hashing (`sha256("aurafx_salt_" + pw)` in `server/db.ts:101-103`) + plaintext `smtpAppPassword` in `db.json` and optional plaintext `mt5_password` in `bot_config.json`.
- **9 `HIGH`**:
  - Blind `mt5.order_send()` loop retry across `FOK -> IOC -> RETURN` without broker reconciliation on timeout (`mt5_engine.py:1150-1188`); `close_all_positions()` closing non-bot manual trades without filtering `pos.magic` (`mt5_engine.py:3580-3609`); in-memory-only candle/cooldown duplicate guards (`mt5_engine.py:198`); zero API rate limiting; deprecated Google OAuth Implicit Grant without PKCE/signed `state`; auto-registration on login typos without email verification; wildcard `cors()`; static `MachineGuid` HWID-only device identity; unsigned installer & unhashed pip wheel downloads.
- **6 `MEDIUM`, 3 `LOW`, 2 `INFORMATIONAL`**:
  - Detailed in `docs/audit/SECURITY_GAP_ANALYSIS.md` (including `SEC-INFO-01`: synthetic equity showcase labeled `"Verified"` requiring legal/marketing disclosure correction).

---

## 8. Tests & Verifications Executed

Because neither repository currently has an automated unit/integration test suite (`0` existing tests — documented as `TD-06`), the following non-destructive integrity & regression checks were actually executed:

1. **Git Working-Tree Integrity Check (`d:\MT5_Auto_Trader`)**:
   - Command: `git status --short`
   - Verified zero tracked files modified (`?? docs/` only).
2. **Python AST Syntax Verification (All 13 `.py` Modules in `d:\MT5_Auto_Trader` & `installer_builder\`)**:
   - Command: `python.exe -c "import ast, pathlib; ..."`
   - Verified every Python module parses cleanly with zero syntax regressions.
3. **TypeScript Static Type Verification (`fx-bot-web`)**:
   - Command: `npx tsc --noEmit` in `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web`
   - Verified zero TypeScript compilation errors.

---

## 9. Test Results

| Verification Check | Executed? | Result |
|---|---|---|
| `git status --short` (`d:\MT5_Auto_Trader`) | Yes | **PASS** (`0` tracked files modified; only `?? docs/` added) |
| Python 3.11 AST Parse (`13/13` `.py` files) | Yes | **PASS** (`PYTHON_AST_OK: 13/13 files parsed cleanly`) |
| `fx-bot-web` TypeScript Check (`npx tsc --noEmit`) | Yes | **PASS** (`TSC_EXIT_CODE=0`) |
| Automated Unit / Integration Tests | Not Present Yet | **N/A** (`0` tests exist in current repositories — tracked as `TD-06`) |

---

## 10. Known Issues & Remaining Risks

- All `7 CRITICAL` and `9 HIGH` security/reliability vulnerabilities remain active in the live prototype (`https://aura-fx-pro.vercel.app`) until the new PostgreSQL-backed `backend/` and hardened Agent adapter replace the prototype endpoints across `TASK 03–12`.
- `C:\Users\gland\Downloads\fx-bot-web-portable\fx-bot-web` is currently **not** initialized as a Git repository (`git status` returned `not a git repository`), so version control discipline should be established before frontend modifications begin.
- Neither Docker Desktop nor a native PostgreSQL 16 server is currently installed on this local Windows workstation (`winget` is available, and official PostgreSQL 16 Windows x64 binaries can be provisioned locally prior to `TASK 03` so all migrations, RLS policies, and triggers are executed against a real PostgreSQL 16 TCP instance).

---

## 11. Manual Actions Required Before Next Task

1. **Review Phase 0 Audit Deliverables**:
   - `docs/audit/PROJECT_AUDIT.md`
   - `docs/audit/EXISTING_ARCHITECTURE.md`
   - `docs/audit/SECURITY_GAP_ANALYSIS.md`
   - `docs/audit/TECHNICAL_DEBT.md`
2. **(Recommended Security Precaution on Live Prototype)**: Do not advertise or accept real customer deposits on `https://aura-fx-pro.vercel.app` while `SEC-CRIT-01` (`/confirm-demo-deposit`) and `SEC-CRIT-03` (`admin@aurafx.vn` / `admin123`) exist on the prototype deployment.
3. **Explicitly Approve `TASK 02`** when ready to proceed to Production SaaS Architecture Design.

---

## 12. Recommended Next Task

- **`TASK 02 — Production SaaS Architecture & Technology Decisions`** (Design-only phase producing `docs/architecture/*`, `docs/architecture/adr/ADR-001..010.md`, `docs/database/*`, `docs/security/*`, `docs/deployment/*`, `docs/project/IMPLEMENTATION_ROADMAP.md`, and `docs/reports/TASK_02_REPORT.md` — incorporating from day one the lessons on Customer-Side Agent lifecycle, License-to-Subscription renewal continuity, strict PostgreSQL 16 non-superuser RLS isolation, DB-enforced monotonic audit hash-chains, and `d:\MT5_Auto_Trader\backend\` modular monolith boundaries).
