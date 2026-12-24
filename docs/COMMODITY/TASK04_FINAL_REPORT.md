# TASK 04 — FINAL REPORT (`Customer-Side Commodity Agent Framework, Windows DPAPI Vault, Lease/Policy Verifier & SQLite WAL Journal`)

- **Date**: `2026-12-23`
- **Status**: `COMPLETED`
- **Prerequisites Reviewed**: `docs/COMMODITY/SECURITY.md`, `docs/COMMODITY/ARCHITECTURE.md`, `shared/contracts/commodity_policy_v1.schema.json`.

## 1. Files Created
- `commodity_agent/app/security/dpapi_vault.py` — `CommodityDPAPIVault` implementing Windows `CryptProtectData` / `CryptUnprotectData` (`_DPAPI_ENTROPY = b"COMMODITY_MXV_AGENT_DPAPI_V1"`), local-only broker credential vaulting, device Ed25519 keypair generation (`SPKI DER SHA-256` fingerprint compatible with backend `crypto.ts`), and recursive `sanitize_for_cloud_or_log()` redaction stripping `password`, `api_secret`, `totp_secret`, `private_key`, `access_token`, `refresh_token`, and nested secret keys.
- `commodity_agent/app/security/lease_verifier.py` — `CommodityLeaseAndPolicyVerifier` verifying Ed25519-signed `APEX-LEASE-V1` entitlement leases (enforcing hard `<= 7200s` / `2-hour` offline grace cap and `DRAIN_AND_PROTECT` expiry posture without blind market liquidation) and `APEX-CMDTY-POLICY-V1` risk/capital-tier policies pinned to `account_id`, `device_fingerprint`, and monotonic `policy_version`.
- `commodity_agent/app/sync/local_journal.py` — `CommodityLocalJournal` SQLite database (`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;`) persisting `commodity_orders_local`, `commodity_fills_local`, `commodity_positions_local`, `idempotency_keys_local`, redacted `event_outbox`, and `local_control_jobs`, plus deterministic `<= 64`-byte `make_commodity_cl_order_id()`.
- `commodity_agent/app/sync/cloud_client.py` — `SignedCommodityCloudClient` building canonical 3-layer Ed25519-signed requests (`X-Device-Timestamp`, `X-Device-Nonce`, `X-Device-Signature`, `Authorization: Bearer <commodity-agent-jwt>`) against `/api/v1/commodity-agent/{heartbeat,sync-state,jobs/claim,jobs/:id/complete}` with pre-serialization secret scrubbing.
- `commodity_agent/app/monitoring/telemetry.py` — Structured redacted JSON telemetry & latency/drift collector.
- `commodity_agent/agent_runner.py` & `commodity_agent/installer/manifest.json` — `CommodityAgentRuntime` orchestration loop and `verify_release_sha256_and_ed25519()` rollback-safe binary update verifier.

## 2. Invariants Enforced
- **Zero cloud custody of broker credentials**: Secrets remain exclusively inside the customer's Windows DPAPI blob and are stripped before logging, SQLite outbox enqueueing, or HTTPS transmission.
- **Strict domain separation from MT5 Agent**: Distinct DPAPI entropy, distinct SQLite WAL journal, and `aud: 'commodity-agent'` JWT separation.

## 3. Verification Commands & Results
- `python -B -m unittest tests.commodity.test_02_security_vault_and_leases -v`: **`3 / 3` tests PASSED** (Windows DPAPI roundtrip & zero secret leakage, Ed25519 `APEX-LEASE-V1` `2h` offline grace cap + `DRAIN_AND_PROTECT` & `APEX-CMDTY-POLICY-V1` signature/version check, SHA-256 + Ed25519 release manifest verification).
