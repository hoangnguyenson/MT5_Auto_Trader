import pg from 'pg';
import { withPrivilegedContext } from './client.ts';
import { uuidv7 } from './schema/utils.ts';

export interface AuditLogInput {
  actorUserId?: string | null;
  actorRole: string;
  tenantUserId?: string | null;
  action: string;
  targetType: string;
  targetId: string;
  reason?: string | null;
  beforeState?: Record<string, unknown> | null;
  afterState?: Record<string, unknown> | null;
  metadata?: Record<string, unknown>;
  ipAddress?: string | null;
  userAgent?: string | null;
  requestId: string;
}

export interface PersistedAuditLogRow {
  id: string;
  seq_no: string;
  prev_hash: string;
  entry_hash: string;
  before_state: Record<string, unknown> | null;
  after_state: Record<string, unknown> | null;
  metadata: Record<string, unknown>;
  created_at: Date;
}

/**
 * Appends an immutable audit log entry inside an active tenant or privileged transaction.
 * `seq_no`, `prev_hash`, and `entry_hash` are overwritten atomically inside the
 * `app_audit_definer` (`SECURITY DEFINER`) `BEFORE INSERT` trigger after acquiring
 * `pg_advisory_xact_lock(2026121101)`.
 */
export async function appendAuditLog(
  client: pg.PoolClient,
  input: AuditLogInput,
): Promise<PersistedAuditLogRow> {
  const placeholderZeros = '0'.repeat(64);
  const res = await client.query<PersistedAuditLogRow>(
    `INSERT INTO public.audit_logs (
       id, seq_no, actor_user_id, actor_role, tenant_user_id,
       action, target_type, target_id, reason,
       before_state, after_state, metadata,
       ip_address, user_agent, request_id, prev_hash, entry_hash
     )
     VALUES (
       $1, 0, $2, $3, $4,
       $5, $6, $7, $8,
       $9::jsonb, $10::jsonb, $11::jsonb,
       $12, $13, $14, $15, $16
     )
     RETURNING id, seq_no, prev_hash, entry_hash, before_state, after_state, metadata, created_at`,
    [
      uuidv7(),
      input.actorUserId ?? null,
      input.actorRole,
      input.tenantUserId ?? null,
      input.action,
      input.targetType,
      input.targetId,
      input.reason ?? null,
      input.beforeState ? JSON.stringify(input.beforeState) : null,
      input.afterState ? JSON.stringify(input.afterState) : null,
      JSON.stringify(input.metadata ?? {}),
      input.ipAddress ?? null,
      input.userAgent ?? null,
      input.requestId,
      placeholderZeros,
      placeholderZeros,
    ],
  );
  return res.rows[0]!;
}

export interface AuditChainVerificationResult {
  valid: boolean;
  totalEntries: number;
  brokenAtSeqNo: number | null;
  reason: string | null;
}

/**
 * Verifies the entire global `audit_logs` SHA-256 hash chain end-to-end:
 * 1. Monotonic contiguous `seq_no = 1..N` with zero gaps.
 * 2. `prev_hash` of `seq_no = 1` equals 64 zeros, and every subsequent `prev_hash`
 *    equals the previous row's `entry_hash`.
 * 3. Every row's `entry_hash` matches `fn_compute_audit_entry_hash(...)`.
 */
export async function verifyAuditHashChain(pool: pg.Pool): Promise<AuditChainVerificationResult> {
  return withPrivilegedContext(pool, 'SYSTEM', null, async ({ client }) => {
    const res = await client.query<{
      seq_no: string;
      prev_hash: string;
      entry_hash: string;
      expected_hash: string;
    }>(
      `SELECT
         a.seq_no,
         btrim(a.prev_hash) AS prev_hash,
         btrim(a.entry_hash) AS entry_hash,
         btrim(
           public.fn_compute_audit_entry_hash(
             a.seq_no,
             a.id,
             a.actor_user_id,
             a.actor_role,
             a.tenant_user_id,
             a.action,
             a.target_type,
             a.target_id,
             a.reason,
             a.before_state,
             a.after_state,
             a.metadata,
             a.ip_address,
             a.user_agent,
             a.request_id,
             a.created_at,
             a.prev_hash
           )
         ) AS expected_hash
       FROM public.audit_logs AS a
       ORDER BY a.seq_no ASC`,
    );

    let expectedSeq = 1n;
    let expectedPrevHash = '0'.repeat(64);

    for (const row of res.rows) {
      const actualSeq = BigInt(row.seq_no);
      if (actualSeq !== expectedSeq) {
        return {
          valid: false,
          totalEntries: res.rowCount ?? 0,
          brokenAtSeqNo: Number(actualSeq),
          reason: `Sequence gap/out-of-order: expected seq_no=${expectedSeq}, got ${actualSeq}`,
        };
      }
      if (row.prev_hash !== expectedPrevHash) {
        return {
          valid: false,
          totalEntries: res.rowCount ?? 0,
          brokenAtSeqNo: Number(actualSeq),
          reason: `prev_hash mismatch at seq_no=${actualSeq}`,
        };
      }
      if (row.entry_hash !== row.expected_hash) {
        return {
          valid: false,
          totalEntries: res.rowCount ?? 0,
          brokenAtSeqNo: Number(actualSeq),
          reason: `Computed SHA-256 entry_hash mismatch at seq_no=${actualSeq}`,
        };
      }
      expectedPrevHash = row.entry_hash;
      expectedSeq += 1n;
    }

    return {
      valid: true,
      totalEntries: res.rowCount ?? 0,
      brokenAtSeqNo: null,
      reason: null,
    };
  });
}
