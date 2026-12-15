# AGENT COMMUNICATION PROTOCOL (`AGENT_COMMUNICATION_PROTOCOL.md`)

- **Document ID**: `ARCH-04`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Transport Evaluation & Selection (`ADR-003`)

| Transport Option | Firewall / Windows VPS NAT Compatibility | Operational & Proxy Reliability | Command Delivery Latency | Verdict |
|---|---|---|---|---|
| **1. Outbound HTTPS REST + Adaptive Short Long-Polling (`15s` hold)** | **100% Compatible** (Standard TCP `443` HTTPS; works through corporate proxies, Cloudflare WAF, and Windows VPS NAT with zero configuration). | **Highest**: Stateless HTTP requests; immune to silent TCP half-open zombie sockets common on Windows VPS RDP/NAT routers. | **`< 0.5s`** when long-poll connection is open; `<= 15s` fallback on standard poll. | **SELECTED PRIMARY PROTOCOL** |
| **2. Persistent WebSockets (`wss://`)** | High, but frequently dropped every 60–120s by intermediate proxies/Cloudflare/NAT without clean TCP RST, requiring complex ping/pong state recovery. | Medium-High operational complexity (sticky connections, deployment drain storms). | `< 0.1s` | Deferred (unnecessary for M5/M15/H1 control commands & Kill-Switch where `<1s` long-poll wakeup is identical in practice). |
| **3. Server-Sent Events (SSE)** | Unidirectional (Cloud -> Agent only); still requires separate HTTPS `POST` calls for heartbeats, acks, and event reporting. | Medium | `< 0.2s` | Not selected (Long-Poll unifies poll + ack + TLS session reuse). |

---

## 2. Cryptographic Identity, Handshake & Token Lifecycle

Zero permanent master API keys are embedded in `ApexSniperVIP.exe` or Python source code.

```mermaid
sequenceDiagram
    participant User as Customer (Agent UI / Browser)
    participant Agent as Windows MT5 Agent (DPAPI + Ed25519)
    participant API as SaaS Backend (/api/v1)
    participant DB as PostgreSQL 16 + Redis

    Note over Agent: 1. First-Run Bootstrap: Generate Ed25519 Keypair\nStore Private Key in Windows DPAPI
    User->>API: Authenticate (Argon2id Login or Browser OAuth PKCE Handoff)
    API-->>Agent: Short-lived User Enrollment Token (5m TTL)
    Agent->>API: POST /api/v1/licenses/activate\n{devicePublicKeyPem, hwidSignalHash, osVersion, deviceLabel}\n+ Enrollment Proof-of-Possession Ed25519 Signature
    API->>DB: Verify Subscription + Lock License FOR UPDATE (check max_devices)\nInsert devices + license_activations + device_sessions
    API-->>Agent: {deviceId, licenseId, deviceAccessToken (15m), deviceRefreshToken (30d),\nsignedEntitlementLease (Ed25519)}

    loop Every 30s Heartbeat / 15s Job Long-Poll
        Agent->>API: POST /api/v1/agent/poll\nAuthorization: Bearer <deviceAccessToken>\nX-Device-Id, X-Timestamp, X-Nonce, X-Signature-Ed25519
        API->>DB: Check Nonce Replay + Verify Ed25519 Sig + Update last_heartbeat_at
        API-->>Agent: {signedEntitlementLease, killSwitchLatched, jobs: [...]}
    end
```

### 2.1 Request Signing & Replay Protection Specification

Every Agent request to `/api/v1/agent/*` MUST include:
- `Authorization: Bearer <device_access_token>` (`15m` TTL JWT bound to `device_id`, `user_id`, `session_id`)
- `X-Device-Id: <uuid>`
- `X-Timestamp: <unix_epoch_ms>`
- `X-Nonce: <16-byte hex CSPRNG>`
- `X-Agent-Version: <semver>`
- `X-Signature-Ed25519: <base64(Ed25519_Sign(device_private_key, canonical_string))>`

Where `canonical_string` is:
```text
METHOD + "\n" + PATH_WITH_QUERY + "\n" + X-Device-Id + "\n" + X-Timestamp + "\n" + X-Nonce + "\n" + SHA256_HEX(RAW_BODY_BYTES)
```

**Server-Side Replay & Spoofing Checks**:
1. Reject with `401 CLOCK_SKEW_EXCEEDED` if `abs(server_now_ms - X-Timestamp) > 60_000` (response includes authoritative `serverTimeIso` so Agent can resync clock offset).
2. Reject with `409 REPLAY_DETECTED` if `(device_id, X-Nonce)` already exists in Redis/DB nonce window (`TTL = 180s`).
3. Verify `X-Signature-Ed25519` against `devices.public_key_pem` for `X-Device-Id`, and verify `devices.status == 'ACTIVE'` and `license_activations.status == 'ACTIVE'`.

### 2.2 Token Refresh, Version Compatibility & Revocation

- **Token Refresh (`POST /api/v1/agent/token/refresh`)**:
  - Rotates `device_refresh_token` (`SHA-256` hash stored in `device_sessions.refresh_token_hash`) within `token_family_id`. Presenting an already-rotated refresh token immediately revokes the entire `token_family_id` and marks a security event.
- **Protocol Version Compatibility**:
  - Server returns `minSupportedAgentVersion` and `protocolVersion: 1`. If `X-Agent-Version < minSupportedAgentVersion`, Gateway returns `426 UPGRADE_REQUIRED` with signed update manifest metadata, halting new trades cleanly until updated.
- **Instant Revocation**:
  - When a user or Admin revokes a device or suspends an account, `devices.status = 'REVOKED'`, `license_activations.status = 'REVOKED'`, and `device_sessions.revoked_at = NOW()` are committed in one transaction. The very next heartbeat/poll (`<= 15–30s`) receives a signed `REVOKED` directive, immediately wiping local tokens and halting new trade generation.
