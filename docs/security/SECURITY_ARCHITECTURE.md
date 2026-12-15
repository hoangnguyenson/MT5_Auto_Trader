# APPLICATION & INFRASTRUCTURE SECURITY ARCHITECTURE (`SECURITY_ARCHITECTURE.md`)

- **Document ID**: `SEC-ARCH-03`
- **Task**: `TASK 02 — Production SaaS Architecture Design` (Rev 2 — Audit Remediated)
- **Date**: `2026-12-11`

---

## 1. Authentication, Session & RBAC Architecture

### 1.1 Password & MFA Cryptography
- **Password Hashing**: **Argon2id** (`memoryCost = 65536` KiB [64 MiB], `timeCost = 3`, `parallelism = 1`, `32-byte` output, `16-byte` CSPRNG per-user salt). Passwords must be `10–128` characters (NIST SP 800-63B compliant).
- **Optional User 2FA / Mandatory Admin 2FA**: RFC 6238 TOTP (`SHA-1`, 6 digits, 30s step); `totp_secret_enc` encrypted at rest using **AES-256-GCM** (`12-byte` IV + `16-byte` auth tag + key version `kv1` loaded exclusively from environment/KMS secret manager, never stored in PostgreSQL).

### 1.2 Short-Lived Access Tokens, Rotating Refresh Token Families & Same-Site Domain Policy
- **Web Access Token**: `15-minute` EdDSA (`Ed25519`) signed JWT held in React memory (not `localStorage`!), containing minimal claims (`sub`, `sid`, `roles`, `ent_v`, `mfa`, `iat`, `exp`).
- **Web Refresh Token**: `30-day` opaque `256-bit` CSPRNG token delivered in an `HttpOnly; Secure; SameSite=Strict; Path=/api/v1/auth` cookie (paired with strict `Origin` header check for CSRF defense). Only `SHA-256(refresh_token)` is stored in `user_sessions.refresh_token_hash`.
- **Mandatory Registrable Root-Domain Alignment (`LOW-02`)**:
  - In production and staging, Frontend (`app.<root-domain>`) and Backend API (`api.<root-domain>`) **MUST** share the same eTLD+1 registrable root domain (or route `/api/*` via same-origin reverse proxy) so browsers treat requests as **same-site** and transmit `SameSite=Strict` cookies on `/api/v1/auth/refresh`. Cross-site public suffixes (e.g., `*.vercel.app` calling `*.onrender.com` without a custom domain) are prohibited in production; in local dev, Vite proxies `/api` on `http://localhost:5173` directly to `http://localhost:4000` (same-origin).
- **Automatic Reuse Detection**: Every `/api/v1/auth/refresh` rotates the refresh token inside `token_family_id`. If an already-consumed token from that family is re-presented, **all sessions in `token_family_id` are immediately revoked**.

### 1.3 Three-Tier Role-Based Access Control (`RBAC`)

| Role | Scope & Capabilities | Mandatory Controls |
|---|---|---|
| **`USER`** | Own tenant data only (`users/me`, own `subscriptions`, `orders`, `licenses`, `devices`, `mt5_accounts`, `execution_jobs`, `affiliate/extend-time`). **Zero access to `/api/v1/admin/*`**. | Verified email required before activating trial or checkout; PostgreSQL RLS binds `app.current_user_id = user.id` and `app.current_role = 'USER'`. |
| **`ADMIN`** | Operational support: view users/subscriptions/payments/agents, suspend abusive users, revoke compromised devices/licenses, reconcile pending manual refunds. | Mandatory TOTP MFA (`mfa_verified == true`), strict IP/rate limits, mandatory `justification` logged to `admin_actions` + `audit_logs`. Cannot alter RBAC roles or global signing keys. |
| **`SUPER_ADMIN`** | Full administrative authority including `ADMIN` role assignment, plan/price catalog updates, global emergency trading halt, and manual payment/subscription overrides. | Bootstrapped via CLI/secret-manager only (never via public registration); mandatory TOTP MFA + high-priority security alert on every action. |

---

## 2. Database Tamper-Evident Audit Chain Architecture (`CRIT-01` Remediated)

To guarantee a **gapless, un-forkable, strictly ordered SHA-256 hash chain** even when concurrent transactions from different tenants run under `FORCE ROW LEVEL SECURITY`:

1. **Dedicated `NOLOGIN BYPASSRLS` Trigger Definer Role (`app_audit_definer`)**:
   - In PostgreSQL 16, `FORCE ROW LEVEL SECURITY` restricts even the table owner unless the active role has `BYPASSRLS`. If an audit trigger ran as `app_rw` (`NOBYPASSRLS`) inside `withTenantContext(userB)`, `SELECT ... FROM audit_logs ORDER BY seq_no DESC LIMIT 1` could not see `userA`'s latest audit entry and would fork the global hash chain!
   - Therefore, migration `0002` creates `CREATE ROLE app_audit_definer NOLOGIN BYPASSRLS;` (never used by any connection pool) and makes `app_audit_definer` the owner of `fn_enforce_audit_log_hash_chain()` declared `SECURITY DEFINER SET search_path = pg_catalog, public` (`REVOKE ALL ON FUNCTION ... FROM PUBLIC; GRANT EXECUTE ON FUNCTION ... TO app_rw;`).
   - Result: `app_rw` remains strictly locked down by `FORCE ROW LEVEL SECURITY` on `SELECT` (Tenant B can never query Tenant A's audit rows), while `fn_enforce_audit_log_hash_chain()` always links to the true global chain tip!

2. **Lock-Ordered Monotonic `seq_no` Assignment Inside `BEFORE INSERT` (Preventing `IDENTITY` Race Inversion)**:
   - Using `GENERATED ALWAYS AS IDENTITY` would evaluate `nextval()` *before* `BEFORE ROW INSERT` acquires `pg_advisory_xact_lock`, allowing two concurrent transactions (`Tx1 -> 101`, `Tx2 -> 102`) to acquire the advisory lock in reverse order (`102` before `101`) and invert `seq_no` vs `prev_hash`.
   - Instead, `audit_logs.seq_no` is defined as `BIGINT NOT NULL UNIQUE` (no pre-lock `IDENTITY` sequence), and `fn_enforce_audit_log_hash_chain()` executes in strict causal order:
     1. `PERFORM pg_catalog.pg_advisory_xact_lock(2026121101);` (serializes concurrent audit writers until commit/rollback).
     2. Validates `before_state`, `after_state`, and `metadata` via `fn_jsonb_contains_forbidden_secret_keys()` (raising `23514` on any forbidden secret key).
     3. Queries `SELECT seq_no, entry_hash INTO v_last_seq, v_prev_hash FROM public.audit_logs ORDER BY seq_no DESC LIMIT 1;`.
     4. Assigns `NEW.seq_no := COALESCE(v_last_seq, 0) + 1;` and `NEW.prev_hash := COALESCE(v_prev_hash, repeat('0', 64));`.
     5. Normalizes `NEW.created_at := COALESCE(NEW.created_at, clock_timestamp());` and computes `NEW.entry_hash := encode(extensions.digest(canonical_payload, 'sha256'), 'hex')` **inside PostgreSQL**, ignoring any caller-supplied hash values!

3. **Append-Only & Off-Database Checkpoint Verification**:
   - `REVOKE UPDATE, DELETE, TRUNCATE ON audit_logs FROM app_rw;` + `BEFORE UPDATE OR DELETE` exception trigger (`42501`).
   - Verification walks `SELECT * FROM audit_logs ORDER BY seq_no ASC`, asserting `seq_no == expected_seq` (`1..N` with zero gaps/inversions) and recomputing every `entry_hash`. Daily signed tip digests (`seq_no`, `entry_hash`) are exported to WORM Object Storage.

---

## 3. Two-Phase Scoped Pre-Tenant Resolution (`HIGH-04` Remediated)

For public/unauthenticated entrypoints where `user_id` is unknown prior to verification (`/auth/login`, `/auth/verify-email`, `/auth/reset-password`, `/payments/webhook/:provider`, `/agent/poll`):
- Handlers **MUST NOT** wrap full business logic in broad `withPrivilegedContext('SYSTEM', ...)`.
- Instead, migration `0002` provides minimal `SECURITY DEFINER SET search_path = pg_catalog, public` resolver functions owned by `app_lookup_definer` (`NOLOGIN BYPASSRLS`), e.g.:
  - `fn_resolve_user_for_login(p_email TEXT)` -> returns `(user_id UUID, status VARCHAR)` only
  - `fn_resolve_user_by_verification_token(p_token_hash CHAR(64), p_token_type VARCHAR)` -> returns `user_id UUID`
  - `fn_resolve_order_tenant(p_order_number VARCHAR)` -> returns `(order_id UUID, user_id UUID)`
  - `fn_resolve_subscription_tenant_by_provider_ref(p_provider_id UUID, p_sub_ref VARCHAR)` -> returns `(subscription_id UUID, user_id UUID)`
  - `fn_resolve_device_tenant(p_device_id UUID)` -> returns `(device_id UUID, user_id UUID, status VARCHAR)`
- Immediately after resolving `user_id`, the handler executes all domain reads and mutations inside **`withTenantContext(resolvedUserId, ...)`**, keeping `FORCE ROW LEVEL SECURITY` active across 100% of tenant operations.

---

## 4. API Perimeter & Secret Redaction Standards

- **Strict CORS**: Exact origin allowlist (`FRONTEND_ORIGINS`) — wildcard `*` is prohibited.
- **Tiered Sliding-Window Rate Limits**:
  - `POST /api/v1/auth/login` & `/register`: `10 req / min / IP` + `5 failed attempts / 15m / email`.
  - `POST /api/v1/auth/forgot-password` & `/verify-email`: `5 req / 15m / IP`.
  - `POST /api/v1/licenses/validate` & `/activate`: `20 req / min / user-or-device`.
  - `POST /api/v1/agent/poll` & `/heartbeat`: `60 req / min / device_id`.
- **Zero Secret Leakage**: Global serializer & error handler redact any key matching `/password|secret|token|authorization|cookie|private_key|api_key|smtp_pass/i` before writing logs or returning errors, and every response carries `X-Request-Id`.
