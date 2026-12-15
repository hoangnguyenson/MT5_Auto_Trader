import { drizzle, type NodePgDatabase } from 'drizzle-orm/node-postgres';
import pg from 'pg';
import { getDatabaseEnv } from '../config/env.ts';
import { buildPgConnectionConfig } from './connection_options.ts';
import * as schema from './schema/index.ts';

export type AppDrizzleTx = NodePgDatabase<typeof schema>;

export type PrivilegedActorRole = 'ADMIN' | 'SUPER_ADMIN' | 'SYSTEM';
export type TenantActorRole = 'USER' | 'AGENT';

export interface DbTxContext {
  client: pg.PoolClient;
  db: AppDrizzleTx;
}

export function createAppDatabasePool(
  connectionString?: string,
  max?: number,
  envOverride?: NodeJS.ProcessEnv,
): pg.Pool {
  const rawUrl = connectionString ?? getDatabaseEnv().appDatabaseUrl;
  const poolMax =
    max ??
    (envOverride?.DB_POOL_MAX
      ? Number.parseInt(envOverride.DB_POOL_MAX, 10) || 20
      : getDatabaseEnv().poolMax);
  const connCfg = buildPgConnectionConfig(rawUrl, envOverride ?? process.env);
  return new pg.Pool({
    ...connCfg,
    max: poolMax,
    idleTimeoutMillis: 30_000,
    connectionTimeoutMillis: 10_000,
  });
}

async function runInRoleScopedTx<T>(
  pool: pg.Pool,
  currentUserId: string,
  currentRole: string,
  fn: (ctx: DbTxContext) => Promise<T>,
): Promise<T> {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    // Activate non-superuser RLS-governed role (app_login itself holds zero table grants)
    await client.query('SET LOCAL ROLE app_rw');
    await client.query(
      `SELECT pg_catalog.set_config('app.current_user_id', $1, true),
              pg_catalog.set_config('app.current_role', $2, true)`,
      [currentUserId, currentRole],
    );

    const db = drizzle(client, { schema });
    const result = await fn({ client, db });
    await client.query('COMMIT');
    return result;
  } catch (err) {
    try {
      await client.query('ROLLBACK');
    } catch {
      // Ignore rollback secondary error
    }
    throw err;
  } finally {
    client.release();
  }
}

/**
 * Executes a database transaction strictly isolated to a single tenant (`userId`)
 * under PostgreSQL 16 `ENABLE` + `FORCE ROW LEVEL SECURITY`.
 */
export async function withTenantContext<T>(
  pool: pg.Pool,
  userId: string,
  fn: (ctx: DbTxContext) => Promise<T>,
  role: TenantActorRole = 'USER',
): Promise<T> {
  if (!userId || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(userId)) {
    throw new Error('withTenantContext requires a valid tenant userId UUID');
  }
  return runInRoleScopedTx(pool, userId, role, fn);
}

/**
 * Unprivileged public/pre-tenant bootstrap context (`app.current_role = 'PUBLIC_BOOTSTRAP'`).
 * Cannot bypass RLS on any tenant or admin table; can only read global catalog tables
 * (`plans`, `plan_prices`, etc.) and invoke narrow `app_lookup_definer` UUID resolvers.
 */
export async function withLookupBootstrapContext<T>(
  pool: pg.Pool,
  fn: (ctx: DbTxContext) => Promise<T>,
): Promise<T> {
  return runInRoleScopedTx(pool, '', 'PUBLIC_BOOTSTRAP', fn);
}

/**
 * Privileged context reserved strictly for RBAC-verified Admin routes,
 * signature-verified Webhook ingestion, and background system maintenance jobs.
 */
export async function withPrivilegedContext<T>(
  pool: pg.Pool,
  actorRole: PrivilegedActorRole,
  actorUserId: string | null,
  fn: (ctx: DbTxContext) => Promise<T>,
): Promise<T> {
  return runInRoleScopedTx(pool, actorUserId ?? '', actorRole, fn);
}
