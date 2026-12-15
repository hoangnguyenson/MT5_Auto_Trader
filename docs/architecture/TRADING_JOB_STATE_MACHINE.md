# TRADING JOB STATE MACHINE (`TRADING_JOB_STATE_MACHINE.md`)

- **Document ID**: `ARCH-05`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — Audit Remediated)
- **Date**: `2026-12-11`

---

## 1. Canonical `job_type` Enumeration (`MED-04` Standardized)

Across Backend API, PostgreSQL `CHECK` constraints, Dashboard UI, and Python Agent Dispatcher, `execution_jobs.job_type` uses this exact 7-value canonical enum:
1. `START_AUTO_TRADE` — Enable live automated scanning & entry on bound MT5 account.
2. `STOP_AUTO_TRADE` — Disable new automated trade entries (existing positions follow protective policy).
3. `APPLY_CONFIG` — Push validated `trading_configurations` version (`config_version`) to Agent.
4. `KILL_SWITCH_FLATTEN_BOT` — Latch Kill-Switch + close **only** bot-opened positions (`pos.magic == config.magic_number`).
5. `KILL_SWITCH_FLATTEN_ALL` — Latch Kill-Switch + close **all** open positions on the MT5 account (requires explicit user double-confirmation).
6. `CLOSE_BOT_POSITION` — Close a specific open bot position by `mt5_ticket` (verified `pos.magic == config.magic_number`).
7. `RECONCILE_ACCOUNT` — Force full MT5 positions, working orders, and historical deals reconciliation report.

---

## 2. 11-State Finite State Machine & Distributed Cloud CAS Claim Fence (`HIGH-05` Remediated)

```mermaid
stateDiagram-v2
    [*] --> CREATED: Dashboard / System creates job\nUNIQUE (user_id, idempotency_key)
    CREATED --> QUEUED: Entitlement & Risk pre-check passed
    CREATED --> CANCELLED: Cancelled before queueing
    CREATED --> EXPIRED: expires_at <= NOW()

    QUEUED --> DELIVERED: Fetched by bound Agent (/agent/poll)
    QUEUED --> CANCELLED: User / Admin cancels
    QUEUED --> EXPIRED: expires_at <= NOW()

    DELIVERED --> ACKNOWLEDGED: Agent persists job in local SQLite & ACKs
    DELIVERED --> QUEUED: Delivery lease (30s) elapsed without ACK
    DELIVERED --> CANCELLED: User / Admin cancels before ACK
    DELIVERED --> EXPIRED: expires_at <= NOW()

    ACKNOWLEDGED --> VALIDATING: Agent checks Lease, Account Binding & MT5 status
    ACKNOWLEDGED --> CANCELLED: User / Admin cancels before Cloud CAS start
    ACKNOWLEDGED --> EXPIRED: expires_at <= NOW()

    VALIDATING --> EXECUTING: Synchronous Cloud CAS Claim\nPOST /api/v1/agent/jobs/:id/start -> 200 OK
    VALIDATING --> FAILED: Local pre-execution validation failed (e.g., MT5 offline)
    VALIDATING --> CANCELLED: Cloud CAS rejected because user cancelled job
    VALIDATING --> EXPIRED: Cloud CAS rejected because expires_at <= NOW()

    EXECUTING --> SUCCEEDED: MT5 confirmed execution & result verified
    EXECUTING --> FAILED: MT5 returned definitive non-executed rejection
    EXECUTING --> UNKNOWN: Execution/heartbeat timeout or ambiguous MT5 response (None / 10012 / 10031 / 10008)

    UNKNOWN --> SUCCEEDED: 4-Surface MT5 Reconciliation matched order/deal
    UNKNOWN --> FAILED: 4-Surface MT5 Reconciliation confirmed order never executed

    SUCCEEDED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
    EXPIRED --> [*]
```

### Mandatory Cloud Atomic CAS Claim Fence (Eliminating `CANCELLED` vs `EXECUTING` Split-Brain)
- After local pre-flight validation passes (`VALIDATING`), the Agent **MUST** call `POST /api/v1/agent/jobs/:id/start` before touching `mt5.order_send` or mutating live state.
- On the Cloud Backend, `/jobs/:id/start` executes an atomic PostgreSQL Compare-And-Swap:
  ```sql
  UPDATE execution_jobs
     SET status = 'EXECUTING', started_at = NOW()
   WHERE id = $1 AND agent_id = $2
     AND status IN ('DELIVERED', 'ACKNOWLEDGED', 'VALIDATING')
     AND expires_at > NOW()
  RETURNING id, status;
  ```
- Once `status = 'EXECUTING'`, Cloud **forbids** transitioning `EXECUTING -> CANCELLED` (`fn_enforce_execution_job_guards()` rejects it!). If the user clicked *Cancel* a millisecond earlier, the CAS returns `0` rows (`409 JOB_ALREADY_CANCELLED_OR_EXPIRED`), and the Agent aborts cleanly without touching MT5!
- *(Exception for safety-critical halt commands: If a local user clicks Emergency Stop directly on the Windows GUI or an inbound poll header carries `killSwitchLatched: true`, local protective halt executes immediately without waiting on job CAS.)*

---

## 3. Four-Surface MT5 Broker Reconciliation Protocol (`HIGH-05` Remediated)

1. **Pre-Send SQLite Intent**: Before `mt5.order_send()`, Agent commits an `ORDER_INTENT` row to local SQLite (`agent_state.db`) with `intent_srv_ts_msc`, `magic_number`, `broker_symbol`, `direction`, `volume`, and `client_order_id = "AURA_" + sha256(source_key)[:18]` placed in `request["comment"]`.
2. **Ambiguous Return Handling**: If `mt5.order_send()` returns `None`, `10012 (TIMEOUT)`, `10031 (CONNECTION)`, `10008 (PLACED)`, or raises an IPC exception, the gateway wrapper **immediately halts any `fill_candidates` fallback loop** (never sending a second `order_send`!) and marks the intent `UNCERTAIN` (`execution_jobs.status = 'UNKNOWN'`).
3. **4-Surface Broker Inspection (Resilient to Pending Working Orders & Broker Comment Truncation)**:
   Once MT5 IPC & broker session are online (`acc.trade_allowed` + fresh tick), `reconcile_uncertain_order()` inspects **all four** MT5 state surfaces:
   - **Surface 1 — Active Working Orders (`mt5.orders_get(symbol=...)`)**: If a live working order matches -> **keep in `UNKNOWN` (in-flight at broker)** until filled or cancelled; **never** mark `FAILED` while a working order is still queued!
   - **Surface 2 — Open Positions (`mt5.positions_get(symbol=...)`)**: Match found -> resolve `UNKNOWN -> SUCCEEDED` with `mt5_ticket = pos.ticket`.
   - **Surface 3 — Historical Deals (`mt5.history_deals_get(t0 - 60s, now + 60s)`)**: Entry deal (`DEAL_ENTRY_IN`) match found -> resolve `UNKNOWN -> SUCCEEDED` (even if position already hit fast SL/TP!).
   - **Surface 4 — Historical Orders (`mt5.history_orders_get(t0 - 60s, now + 60s)`)**: Order found in terminal `ORDER_STATE_REJECTED` / `ORDER_STATE_CANCELED` / `ORDER_STATE_EXPIRED` with zero deals -> resolve `UNKNOWN -> FAILED`.
   - **Dual Matching Rule (Handling Broker Comment Overwrites)**:
     - *Primary Match*: `magic == intent.magic_number` AND `client_order_id in str(comment)`.
     - *Fallback Composite Match* (when broker bridge truncates or overwrites `comment`): `magic == intent.magic_number` AND `symbol == intent.broker_symbol` AND `order_or_deal_direction == intent.direction` AND `abs(volume - intent.volume) < 1e-6` AND `time_msc BETWEEN (intent.srv_ts_msc - 5000) AND (intent.srv_ts_msc + 90000)` AND `ticket NOT IN known_prior_tickets`.
   - Only when **all 4 surfaces** show zero matching working order, open position, historical deal, or filled order **after broker server time has advanced `>= 45s` past `intent.srv_ts_msc`** does the reconciler mark `UNKNOWN -> FAILED (CONFIRMED_NOT_EXECUTED)`.
