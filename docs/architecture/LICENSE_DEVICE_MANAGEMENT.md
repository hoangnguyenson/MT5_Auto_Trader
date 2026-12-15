# LICENSE & CRYPTOGRAPHIC DEVICE MANAGEMENT (`LICENSE_DEVICE_MANAGEMENT.md`)

- **Document ID**: `ARCH-11`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — Audit Remediated)
- **Date**: `2026-12-11`

---

## 1. Persistent Tenant License Model (Renewal, Upgrade & Downgrade Continuity)

- **Renewal & Upgrade Continuity**: A `License` (`licenses`) is a persistent tenant software credential (`is_primary = TRUE`, `UNIQUE (user_id) WHERE is_primary = TRUE`) referencing `current_subscription_id` (updated atomically whenever a subscription renews, tops up via 15% affiliate credits, upgrades `BASIC -> PRO`, or supersedes `Fixed <-> Recurring`), while every transition is recorded in append-only **`license_events`**. Active Windows Agent `license_activations`, `devices`, and `mt5_accounts` remain 100% uninterrupted!
- **Deterministic Downgrade Quota Reduction (`MED-03` — Devices AND MT5 Accounts)**:
  When a subscription downgrades (e.g., `PRO` -> `BASIC` or `EXPIRED -> FREE`):
  1. **Excess Active Devices**: If active `license_activations` count exceeds the new `max_activated_devices`, the most recently active `max_activated_devices` (ordered by `last_revalidated_at DESC, activated_at DESC`) remain `ACTIVE`, while excess older activations transition `ACTIVE -> DEACTIVATED` (`termination_reason = 'QUOTA_REDUCED_ON_DOWNGRADE'`) with `device_sessions` revoked and `license_events` + `device_events` logged.
  2. **Excess Bound MT5 Accounts**: Likewise, `mt5_accounts` are partitioned by `account_mode` (`REAL` vs `DEMO`). The most recently synced `max_real_mt5_accounts` (`REAL`) and `max_demo_mt5_accounts` (`DEMO`) (ordered by `last_synced_at DESC NULLS LAST, created_at DESC`) remain `ACTIVE`; any excess accounts transition `ACTIVE -> SUSPENDED_QUOTA` (halting new automated entries on those accounts while allowing the user to pick which account to keep active on the Web Dashboard).

---

## 2. Anti-Squatting MT5 Account Ownership Verification (`MED-02` Remediated)

To prevent a malicious user from guessing numeric MT5 login IDs on the Web Dashboard and squatting `(mt5_login, broker_server)` before the legitimate trader connects:
- Creating an MT5 account record manually from the Web Dashboard sets `mt5_accounts.status = 'PENDING_AGENT_PROOF'`.
- Partial unique index `uq_mt5_active_login_server` applies **only** to `WHERE status = 'ACTIVE'`.
- An `mt5_accounts` row transitions to `'ACTIVE'` **only when the customer's authenticated Windows Agent verifies live local `mt5.account_info()` IPC attachment** matching `(login, server)` (`ownership_verified_at = NOW()`). If another `PENDING_AGENT_PROOF` draft existed for that `(mt5_login, broker_server)`, the unverified draft remains blocked while the proven live terminal owner claims `ACTIVE`.

---

## 3. Cryptographic Device Identity (`ADR-008`) & Recovery Workflows

1. **Three-Layer Device Authentication**:
   - **Primary**: Per-device **Ed25519 keypair** (`public_key_pem` registered on server; private key generated locally & DPAPI-encrypted). Every `/api/v1/agent/*` call carries `X-Signature-Ed25519` over `METHOD + PATH + DeviceId + Timestamp + Nonce + SHA256(Body)`.
   - **Session**: Revocable `device_sessions` (`15m` Access JWT + `30d` single-use rotating Refresh Token family).
   - **Clone Signal**: `hwid_signal_hash` + concurrent IP / Refresh-Token Family Reuse trap (`CLONE_SUSPECTED`).
2. **Concurrency-Safe Activation Quota**:
   - `fn_enforce_license_max_devices()` locks parent `licenses` row `FOR UPDATE` before checking `COUNT(*) WHERE status = 'ACTIVE' < max_devices`.
3. **Self-Service Device Replacement & Recovery**:
   - Reinstall in same Windows account reuses `%LOCALAPPDATA%\ApexSniperVIP\data\device_credentials.dpapi` (`0` slots consumed).
   - New VPS / Windows OS wipe uses Web Dashboard **[Replace Device]** (`ACTIVE -> DEACTIVATED` + instant `device_sessions` revocation, bounded to `5` replacements per UTC month to prevent casual seat sharing).
