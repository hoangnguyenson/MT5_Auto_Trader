# MT5 CREDENTIAL & TRADING SAFETY SECURITY MODEL (`MT5_SECURITY_MODEL.md`)

- **Document ID**: `SEC-ARCH-01`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Zero-Cloud-Custody MT5 Credential Policy (`ADR-004`)

### Why Storing Trading-Enabled MT5 Passwords in the Cloud Is Unacceptable Here
Unlike read-only investor passwords, an **MT5 Master Trading Password** grants full authority to open/close leveraged positions on a customer's live brokerage capital (and on some brokers, internal sub-account transfers). Storing master passwords in a SaaS cloud database creates a catastrophic single-point-of-compromise honeypot.

### Approved Production Credential Model
1. **Customer Enters MT5 Credentials Only Into Official MetaTrader 5 (`terminal64.exe`)**:
   - Official MT5 encrypts and manages broker login credentials inside its own protected Windows terminal vault.
2. **Local Named-Pipe IPC Attachment (`mt5.initialize()`)**:
   - The customer-side Windows Agent attaches to the already-authenticated local `terminal64.exe` process via `mt5.initialize()` (`mt5_engine.py:272, 281`) **without needing the MT5 password**.
3. **Elimination of Plaintext `bot_config.json` Password Field (`SEC-CRIT-07` Fix)**:
   - The Agent adapter sanitizes `mt5_password = ""` before writing `bot_config.json`. If a customer explicitly opts into unattended terminal auto-login on their private Windows VPS, that optional credential is stored **locally only** inside `%LOCALAPPDATA%\ApexSniperVIP\data\local_mt5_vault.dpapi` encrypted with **Windows DPAPI (`CryptProtectData`, user-scoped) + AES-256-GCM**, and is **never transmitted over the network or uploaded to the Cloud API**.
4. **Cloud Database Stores Strictly Non-Sensitive Metadata**:
   - `mt5_accounts` stores only `mt5_login` (digits), `broker_name`, `broker_server`, `account_mode` (`DEMO`/`REAL`), Prop Firm profile settings, and latest equity/drawdown telemetry. PostgreSQL triggers reject any JSONB payload containing `password` or `mt5_password` keys.

---

## 2. Four-Layer Trading Authorization Model

Every automated trade or remote trading job must pass **four distinct, independent authorization gates**:

1. **Layer 1 — Application & Device Authentication**:
   - Valid `USERS.status == 'ACTIVE'`, active `DEVICES.status == 'ACTIVE'`, unrevoked `device_sessions`, and verified Ed25519 request signature.
2. **Layer 2 — Subscription & Entitlement Authorization**:
   - Valid Ed25519-signed Entitlement Lease with `can_execute_new_trades == true`, account mode permitted (`allow_real_mt5` if `trade_mode == REAL`), strategy included in `allowed_strategies`, and `lot <= entitlement.max_lot_size`.
3. **Layer 3 — Independent Trading Safety & Risk Guard (`agent/risk_guard.py`)**:
   - Enforced **independently** of AI/strategy scoring right before `mt5.order_send`:
     - `kill_switch_latched == False` (Account & Global Kill Switch)
     - `auto_trade_enabled == True`
     - `lot <= min(config.max_lot_cap, entitlement.max_lot_size)`
     - `open_bot_positions < config.max_open_trades` and `open_symbol_positions < config.max_trades_per_symbol`
     - `daily_dd_pct < config.max_daily_dd_pct` and `overall_dd_pct < config.max_total_dd_pct`
     - Zero unresolved `UNCERTAIN` orders on the target symbol
     - Persistent SQLite `candle_lock` & `client_order_id` idempotency check
4. **Layer 4 — Broker / MT5 Execution Verification & Reconciliation**:
   - Verifies `terminal_info().trade_allowed`, `account_info().trade_expert`, `account_info().trade_allowed`, live symbol tick freshness, and broker `retcode == TRADE_RETCODE_DONE` (with mandatory `positions_get` / `history_deals_get` reconciliation on timeout/ambiguous responses).

---

## 3. Emergency Kill Switch Design (3 Scopes)

1. **Strategy / Auto-Trade Pause (`STOP_AUTO_TRADE`)**: Immediately sets `auto_trade_enabled = False`, preventing any new entries while allowing existing positions to run under Break-Even/Trailing protection.
2. **Account Emergency Kill Switch (`POST /api/v1/trading/kill-switch`)**:
   - Sets `trading_configurations.kill_switch_latched = TRUE` and `auto_trade_enabled = FALSE` in PostgreSQL and dispatches high-priority `KILL_SWITCH` job (also carried directly as `killSwitchLatched: true` in every `/agent/poll` response so it takes effect even if job queue lags!).
   - Respects explicit scope: **`BOT_POSITIONS_ONLY` (Default — closes only positions where `pos.magic == config.magic_number`)** or `ALL_ACCOUNT_POSITIONS` (only when explicitly confirmed by customer).
   - Remains **latched** across Agent/Windows restarts until the customer explicitly resets the Kill Switch.
3. **Global Platform Safety Halt (`SUPER_ADMIN`)**: Emergency system setting (`global_trading_halt = true`) halting new automated order openings across all connected Agents during critical broker/feed incidents without closing customer positions.
