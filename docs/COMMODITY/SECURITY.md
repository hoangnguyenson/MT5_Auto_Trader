# AUTO COMMODITY TRADER — SECURITY, LEGAL & MVP ROADMAP (`SECURITY.md`, `LEGAL_CHECKLIST.md`, `MVP_ROADMAP.md`)

This document indexes the canonical security controls; dedicated standalone files `SECURITY.md`, `LEGAL_CHECKLIST.md`, `DATABASE_SCHEMA.md`, and `MVP_ROADMAP.md` are maintained alongside this specification.

## 1. Security Controls (`SECURITY.md` Canonical Specification)

1. **Network & Transport Security**:
   - Outbound-only HTTPS (`TLS 1.2+` with certificate verification ON) from Customer Agent to SaaS Backend and `wss://` to approved broker gateway.
   - Strict CORS allowlist, `Helmet` CSP (`default-src 'none'`, `frame-ancestors 'none'`), and double-submit CSRF on web cookies.
2. **Zero Cloud Broker-Credential Custody**:
   - Local broker credentials encrypted via Windows `CryptProtectData` DPAPI (`CRYPTPROTECT_UI_FORBIDDEN`, domain-isolated entropy `COMMODITY_MXV_AGENT_DPAPI_V1`).
   - Backend Zod schemas + `assertZeroCommodityCredentialFields()` reject any payload containing `password`, `cqg_password`, `api_secret`, `member_token`, `private_key`, or `secret` (`400 COMMODITY_SECRET_UPLOAD_FORBIDDEN`).
   - PostgreSQL `BEFORE INSERT OR UPDATE` trigger `public.fn_redact_sensitive_jsonb()` scrubs sensitive keys at the database engine layer.
3. **Cryptographic Device Identity, JWT Audience Separation & Signed Policies**:
   - Device Ed25519 SPKI keypair generated locally; every `/api/v1/commodity-agent/*` request carries canonical Ed25519 signature + `±60s` timestamp + single-use 16-byte hex `nonce`.
   - Separate JWT audience `'commodity-agent'` prevents cross-audience token confusion between Web (`'web-api'`), MT5 Agent (`'mt5-agent'`), and Commodity Agent (`'commodity-agent'`).
   - Entitlement leases (`APEX-LEASE-V1`) and Commodity Risk/Tier Policies (`APEX-CMDTY-POLICY-V1`) are Ed25519-signed by the server and verified offline by the Agent before every order.
4. **PostgreSQL 16 `FORCE ROW LEVEL SECURITY` & Immutable Audit Trail**:
   - Runtime DB user `app_login` holds `0` direct table grants and switches to `NOBYPASSRLS` role `app_rw` inside `withTenantContext()`.
   - `ENABLE` + `FORCE ROW LEVEL SECURITY` enforced on 100% of `commodity_*` tables.
   - Append-only triggers (`fn_forbid_append_only_mutation()`) + `REVOKE UPDATE, DELETE` protect `commodity_fills`, `commodity_execution_events`, and `commodity_execution_job_events`.
   - Every sensitive user/admin/agent mutation appends to the global advisory-locked SHA-256 hash-chained `audit_logs`.
5. **No Remote Arbitrary Code Execution**:
   - Cloud control jobs use a fixed, enum-validated command vocabulary (`START_STRATEGY`, `STOP_STRATEGY`, `APPLY_POLICY`, `KILL_SWITCH_STOP_NEW`, `EMERGENCY_CLOSE_POSITIONS`, `RECONCILE_BROKER_STATE`) — zero dynamic `eval`/`exec` or shell command execution.
