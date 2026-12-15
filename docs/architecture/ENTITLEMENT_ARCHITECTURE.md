# ENTITLEMENT ARCHITECTURE (`ENTITLEMENT_ARCHITECTURE.md`)

- **Document ID**: `ARCH-10`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Separation of Billing Status from Feature Permissions

Neither the React Frontend nor the Windows Python Agent ever infers permissions from plan names like `"BASIC 3 Tháng"` or `"PRO"`. Instead, authorization flows through a dedicated **Entitlement Service**:

```text
User (users.entitlement_version)
  └── Active / Grace Subscription (subscriptions)
        └── Plan (plans)
              └── Normalized Plan Entitlements (entitlement_features + entitlements)
                    └── Compiled Immutable Snapshot (subscription_entitlement_snapshots)
                          └── Ed25519-Signed Agent Lease (15m TTL + 2h Offline Grace)
```

---

## 2. Canonical Entitlement Feature Catalog (Aligned 1:1 With `config.py`)

This resolves `TD-05` (strategy naming drift between prototype web and desktop engine) by standardizing on the exact 7 production strategy identifiers from `d:\MT5_Auto_Trader\config.py:20-28`:

| Feature Code | Type | `FREE` (7-Day Trial) | `BASIC` (`1/3/6/12M`) | `PRO` (`1/3/6/12M`) |
|---|---|---|---|---|
| `can_execute_new_trades` | `BOOLEAN` | `true` (Demo only) | `true` | `true` |
| `allow_demo_mt5` | `BOOLEAN` | `true` | `true` | `true` |
| `allow_real_mt5` | `BOOLEAN` | **`false`** | **`true`** | **`true`** |
| `max_demo_mt5_accounts` | `INTEGER` | `1` | `1` (`2` on `B12`) | `2` (`3` on `P6`, `5` on `P12`) |
| `max_real_mt5_accounts` | `INTEGER` | `0` | `1` | `3` (`4` on `P6`, `5` on `P12`) |
| `max_activated_devices` | `INTEGER` | `1` | `1` (`2` on `B12`) | `2` (`3` on `P6`, `5` on `P12`) |
| `max_execution_agents` | `INTEGER` | `1` | `1` (`2` on `B12`) | `2` (`3` on `P6`, `5` on `P12`) |
| `max_lot_size` | `DECIMAL` | `0.01` | `0.50` (`1.00` on `B12`) | `null` (Unlimited, subject to Risk Guard) |
| `max_symbols` | `INTEGER` | `2` | `5` | `13` (All catalog symbols) |
| `allowed_categories` | `JSON_ARRAY` | `["FOREX","GOLD"]` | `["FOREX","GOLD"]` | `["FOREX","GOLD","INDEX","ENERGY","CRYPTO"]` |
| `allowed_strategies` | `JSON_ARRAY` | `["TREND_PULLBACK_EMA"]` | `["TREND_PULLBACK_EMA", "SCALP_EMA_RIBBON_M5", "VOLATILITY_BREAKOUT", "BB_RSI_SNIPER_SCALP"]` | All `7` strategies incl. `"AI_SUPER_SYNTHESIS"`, `"TURBO_MULTI_WAVE_SCALPER"`, `"MICRO_BREAKOUT_M1_M5"` |
| `allow_ai_18d` | `BOOLEAN` | `false` | `false` | **`true`** |
| `allow_tournament_7` | `BOOLEAN` | `false` | `false` | **`true`** |
| `allow_prop_firm_shield` | `BOOLEAN` | `false` | `false` | **`true`** |
| `allow_news_shield` | `BOOLEAN` | `false` | `true` | `true` |
| `max_backtest_days` | `INTEGER` | `30` | `365` | `3650` |
| `support_tier` | `STRING` | `"COMMUNITY"` | `"STANDARD"` (`"PRIORITY"` on `B6/B12`) | `"VIP_24_7"` |

When a user has **no active/grace subscription** (`EXPIRED`, `SUSPENDED`, or `PENDING`), the compiler emits a `RESTRICTED_EXPIRED` or `SUSPENDED` snapshot with `can_execute_new_trades = false`, `allow_demo_mt5 = false`, `allow_real_mt5 = false`, and `max_lot_size = 0`.

---

## 3. Real-Time Propagation to Connected Windows Agents & Offline Policy

1. **Monotonic `entitlement_version`**:
   - Every time a customer purchases, renews, upgrades, expires, or is suspended, `EntitlementService.recompileSnapshot(tx, userId)` increments `users.entitlement_version`, marks the old snapshot `is_current = FALSE`, and inserts the new `is_current = TRUE` snapshot in the same PostgreSQL transaction.
2. **Push-on-Poll Delivery (`<= 15–30s` Convergence)**:
   - Every `/api/v1/agent/poll` and `/api/v1/agent/heartbeat` response includes the latest **Ed25519-signed Entitlement Lease** (`kid`, `userId`, `deviceId`, `licenseId`, `entitlementVersion`, `effectiveStatus`, `quotas`, `serverTimeUtc`, `onlineExpiresAt = now + 15m`, `offlineGraceExpiresAt = Math.min(subscriptionExpiresAt, now + 2h)`).
3. **Temporary Cloud Unreachability Behavior**:
   - Notice the strict bound `offlineGraceExpiresAt = Math.min(subscriptionExpiresAt, now + 2h)`:
     - An Agent **cannot** use the 2-hour network-drop grace window to trade *past* a known `subscriptionExpiresAt` timestamp!
     - If the cloud becomes unreachable while the subscription still has days remaining, the Agent may continue executing for up to **2 hours** on its last valid Ed25519-signed lease, after which `RiskGuard` pauses **new trade entries** while continuing protective SL/Break-Even/Trailing management on already-open positions.
