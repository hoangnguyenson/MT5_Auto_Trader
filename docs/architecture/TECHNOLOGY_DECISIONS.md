# TECHNOLOGY DECISIONS (`TECHNOLOGY_DECISIONS.md`)

- **Document ID**: `ARCH-02`
- **Task**: `TASK 02 — Production SaaS Architecture Design`
- **Date**: `2026-12-11`

---

## 1. Guiding Principles

1. **Zero Gratuitous Tech Replacement (Master Rule #4)**: The companion website (`fx-bot-web`) already runs **Node.js + TypeScript + Express + React 19 + Vite 6 + TailwindCSS 4**, and the trading tool (`d:\MT5_Auto_Trader`) runs **Python 3.11 + PySide6 + MetaTrader5 + LightGBM + PyTorch**. Introducing a third language (Go, Java, Rust, or switching backend to Python/Django while frontend types are TypeScript) would fragment shared schemas without solving any actual bottleneck.
2. **Real PostgreSQL 16 TCP First**: All persistence, migrations, Row-Level Security (`FORCE ROW LEVEL SECURITY`), non-superuser role grants (`app_login -> app_rw`), and concurrency locks must run and be tested on a **real PostgreSQL 16 TCP server** via `node-postgres` (`pg.Pool`).

---

## 2. Approved Production Stack Matrix

| Layer | Approved Technology | Version / Package | Technical Justification |
|---|---|---|---|
| **Backend Runtime & Language** | **Node.js LTS + TypeScript (ESM, Strict)** | Node `>= 22` (`v24.19.0` verified locally), TypeScript `5.7+` | Shares domain types with `fx-bot-web`, native `node:crypto` Ed25519 / AES-256-GCM / SHA-256 support, high-concurrency async I/O for Agent long-polling and webhooks. |
| **Backend Location** | **`d:\MT5_Auto_Trader\backend\`** | Modular Monolith (`src/modules/*`, `src/db/*`) | Approved by Product Owner (Decision A): keeps Python Trading Engine untouched at repo root and connects cleanly to `fx-bot-web` without destructive UI rewrites. |
| **HTTP Framework & Validation** | **Express `4.21+` + `zod` + `helmet`** | `express`, `zod`, `helmet`, `cors` | Preserves familiarity with existing `fx-bot-web` Express routing while adding strict runtime request/response validation, raw-body webhook buffers, correlation IDs, and security headers. |
| **Primary Relational Database** | **PostgreSQL 16** | Native PostgreSQL `16.x` over TCP (`pg`) | ACID transactions, composite foreign keys, column-targeted `ON DELETE SET NULL (<col>)`, partial unique indexes, `pgcrypto`, advisory-locked `SECURITY DEFINER` audit hash-chaining, and native `ROW LEVEL SECURITY` (`FORCE ROW LEVEL SECURITY`) across all 41 canonical tables. |
| **ORM & SQL Migration Strategy** | **Drizzle ORM + Raw Versioned SQL Migrations** | `drizzle-orm`, `pg`, custom `migrate.ts` runner | Drizzle provides zero-overhead type-safe queries with explicit `pg.PoolClient` transaction binding, while raw `.sql` migration files (`0001_*.sql`, `0002_*.sql`) give 100% control over `CREATE ROLE`, `FORCE ROW LEVEL SECURITY`, composite FKs, `CHECK` constraints, and PL/pgSQL triggers that generic ORM auto-generators cannot express safely. |
| **Password Hashing** | **Argon2id** | `@node-rs/argon2` (or `argon2` / Node `crypto.scrypt` fallback only if native binary unavailable; `@node-rs/argon2` provides prebuilt Windows/Linux x64 N-API binaries) | OWASP #1 recommendation (`memoryCost: 65536` KiB = 64 MiB, `timeCost: 3`, `parallelism: 1`). Clean database start approved (Decision B: zero legacy static-salt SHA-256 hashes imported). |
| **Token & Lease Cryptography** | **Ed25519 (RFC 8032) + SHA-256 Refresh Token Families** | Native `node:crypto` (`ed25519`) + existing pure-Python Ed25519 verifier in `auth_license.py` | Asymmetric signing ensures only the Auth/Entitlement service holds the private signing key; customer Windows Agents verify signed leases and jobs offline/online using a **pinned** public key (`kid`-versioned). |
| **Rate Limiting, Replay Cache & Queue** | **Redis 7 (with PostgreSQL `FOR UPDATE SKIP LOCKED` durable fallback)** | `ioredis` (optional in single-node dev via unified `RateLimitAndQueueStore` interface backed by PostgreSQL when `REDIS_URL` is unset) | Production uses Redis for sub-millisecond sliding-window rate limits and Agent nonce replay protection, while durable PostgreSQL tables guarantee zero lost jobs or webhooks even if Redis restarts. |
| **Customer-Side MT5 Agent** | **Python `3.11.9` + Local `sqlite3` (WAL) + Windows DPAPI (`ctypes.windll.crypt32`)** | Stdlib `sqlite3`, `ctypes` DPAPI, `cryptography` / pure-Python Ed25519, `requests` | Zero breaking changes to `mt5_engine.py` / `ai_learner.py`; `sqlite3` is built into Python 3.11 for ACID local order-intent persistence; Windows DPAPI encrypts device private keys & refresh tokens bound to the Windows user account. |
| **Automated Testing** | **Vitest (Backend/DB) + Python `unittest`/`pytest` (Agent/MT5 Mocked)** | `vitest`, `supertest`, Python `unittest.mock` | Executes real SQL migrations & concurrency tests against real PostgreSQL 16 TCP (`pg.Pool`) and mocked MT5 order reconciliation tests with **zero real-money trades** (Master Rule #13). |
| **Logging & API Docs** | **Structured Redacted JSON Logger + OpenAPI 3.1** | Redacted JSON logger + OpenAPI 3.1 spec (`/api/v1/openapi.json`) | Enforces Master Rule #12 (automatic recursive secret redaction) and Phase 7 OpenAPI requirement. |
