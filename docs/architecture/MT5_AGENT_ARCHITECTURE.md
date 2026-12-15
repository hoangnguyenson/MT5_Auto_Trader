# MT5 EXECUTION AGENT ARCHITECTURE (`MT5_AGENT_ARCHITECTURE.md`)

- **Document ID**: `ARCH-03B`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — Audit Remediated)
- **Date**: `2026-12-11`

---

## 1. Preserved Core Engine & Non-Invasive Adapter Boundary (`HIGH-05` Remediated)

`MT5TradingEngine` (`mt5_engine.py`), `AISelfLearningEngine` (`ai_learner.py`), `indicators.py`, `backtest_engine.py`, `news_filter.py`, and `config.py` are **preserved without modifying trading strategy or AI 18D logic**.

Because `MT5TradingEngine.execute_signal()` (`mt5_engine.py:1156-1188`) iterates over `fill_candidates` (`FOK -> IOC -> RETURN`) calling `mt5.order_send()` internally, and internal drawdown/target guards (`mt5_engine.py:942, 954, 971, 986, 992`) call `self.close_all_positions()`, `agent/engine_adapter.py` enforces safety at the **exact runtime execution seams**:

1. **Gateway-Level `order_send` Interceptor (`SafeMT5OrderGateway`)**:
   - Wraps the `mt5.order_send` callable used by `MT5TradingEngine` under `MT5_IPC_LOCK`:
     - **For `TRADE_ACTION_DEAL` Market Entries**: Enforces `RiskGuard` + writes pre-send SQLite `ORDER_INTENT` (`client_order_id` injected into `request["comment"]`). If `mt5.order_send` returns an **ambiguous/timeout result** (`None`, `10012 TRADE_RETCODE_TIMEOUT`, `10031 TRADE_RETCODE_CONNECTION`, `10008 TRADE_RETCODE_PLACED`), the interceptor **latches `UNCERTAIN` on that symbol and immediately blocks subsequent `fill_candidates` loop iterations** in `execute_signal()` so a second duplicate `order_send` can **never** fire before 4-surface broker reconciliation completes! (Only definitive unsupported-filling rejections like `10030 TRADE_RETCODE_INVALID_FILL` are permitted to try the next `fill_mode` within the same `execute_signal` call.)
2. **Instance-Level `engine.close_all_positions` Override (`Magic-Scoped Close`)**:
   - Replaces `engine.close_all_positions` on the live `MT5TradingEngine` instance with `safe_close_positions(reason, scope='BOT_POSITIONS_ONLY')`:
     - By default (`BOT_POSITIONS_ONLY` — used for all automatic Daily DD, Overall DD, Prop Target, Consistency, Weekend Shield, and `KILL_SWITCH_FLATTEN_BOT` actions), **only** positions where `int(pos.magic) == int(engine.config.magic_number)` are closed, leaving customer manual trades and other EAs untouched!
     - `scope='ALL_ACCOUNT_POSITIONS'` is executed **only** when triggered by an explicit customer `KILL_SWITCH_FLATTEN_ALL` command.
     - Checks `res.retcode == mt5.TRADE_RETCODE_DONE` per position, retries unsupported filling modes (`10030`) safely for `position=pos.ticket` (closing an existing `position` ticket in MT5 hedging mode is inherently ticket-scoped), and reports any failed close (`10018 MARKET_CLOSED`, etc.) as a `CRITICAL` `agent_events` alert.
3. **Persistent SQLite State Hydration**:
   - Hydrates `engine.last_entry_candle_time` and `engine.last_trade_time` from `%LOCALAPPDATA%\ApexSniperVIP\data\agent_state.db` on startup and persists updates atomically on every fill/close.

---

## 2. Internal 16-Module Agent Architecture

1. **Agent Bootstrapper (`agent/bootstrap.py`)** — Directory separation (`Programs\ApexSniperVIP` vs `ApexSniperVIP\data`), single-instance mutex, SQLite WAL init.
2. **Authentication Manager (`agent/auth_manager.py`)** — User enrollment -> rotating `device_sessions` (`15m` Access JWT + `30d` single-use Refresh Token).
3. **Device Identity Manager (`agent/device_identity.py`)** — DPAPI-encrypted Ed25519 keypair + secondary `hwid_signal_hash`.
4. **License & Entitlement Validator (`agent/license_validator.py`)** — Compile-time pinned Server Ed25519 public key verification + `offlineGraceExpiresAt <= min(subExpiresAt, now + 2h)`.
5. **Cloud Communication Client (`agent/cloud_client.py`)** — Outbound HTTPS TLS 1.3 + `X-Signature-Ed25519` PoP headers.
6. **Heartbeat Manager (`agent/heartbeat.py`)** — `30s` active / `60s` idle telemetry + instant `killSwitchLatched` & `entitlementVersion` pickup.
7. **MT5 Connector (`agent/mt5_connector.py`)** — Kernel process snapshot (`<0.15ms`) + IPC health monitor (`ONLINE` | `BROKER_DISCONNECTED` | `TERMINAL_OFFLINE`).
8. **Trading Engine Adapter (`agent/engine_adapter.py`)** — `SafeMT5OrderGateway`, magic-scoped `close_all_positions` override, 4-surface `UNKNOWN` reconciler.
9. **Job Dispatcher (`agent/job_dispatcher.py`)** — Executes canonical 7 `job_type` commands (`START_AUTO_TRADE`, `STOP_AUTO_TRADE`, `APPLY_CONFIG`, `KILL_SWITCH_FLATTEN_BOT`, `KILL_SWITCH_FLATTEN_ALL`, `CLOSE_BOT_POSITION`, `RECONCILE_ACCOUNT`) with mandatory Cloud CAS `POST /api/v1/agent/jobs/:id/start` fence before `EXECUTING`.
10. **Execution State Manager (`agent/local_state.py`)** — Manages `local_jobs`, `order_intents`, `candle_locks`, `event_outbox`.
11. **Independent Risk Guard (`agent/risk_guard.py`)** — Enforces signed lease, `kill_switch_latched`, max lot, max open bot trades, daily/total DD, and zero `UNCERTAIN` symbol lock.
12. **Event Reporter (`agent/event_reporter.py`)** — Durable SQLite outbox flushing UUIDv7-deduplicated batches to `/api/v1/agent/events`.
13. **Local SQLite Database (`agent_state.db`)** — `journal_mode=WAL`, `synchronous=FULL`.
14. **Secure Configuration Manager (`agent/secure_config.py`)** — Windows DPAPI (`CryptProtectData`) vault; strips `mt5_password` from plaintext `bot_config.json`.
15. **Logging Module (`agent/logger.py`)** — Secret-redacting JSONL + UI log sink.
16. **Update Manager (`agent/updater.py`)** — Ed25519 release manifest + SHA-256 checksum + Authenticode verification when `0` `DISPATCHING`/`UNCERTAIN` intents exist.

---

## 3. Offline, Disconnect & Expiration Behavior Matrix

- **Cloud / Internet Outage**: Continues managing Break-Even, 5-Tier Profit Ratchet, Trailing Stop, and Drawdown Brakes on open trades; allows new entries only while signed `offlineGraceExpiresAt` (`<= 2h` and `<= subExpiresAt`) is valid; **never** force-closes customer positions on cloud disconnect.
- **Subscription / License Expiry**: Immediately halts new trade generation (`can_execute_new_trades = false`); manages already-open bot trades per explicit customer `shutdown_policy` (`DRAIN_AND_PROTECT` default).
- **Device Revocation / Logout**: Immediately halts new trades, wipes DPAPI session tokens, and leaves existing broker-side native SL/TP orders untouched (`LEAVE_AT_BROKER_SL_TP`).
