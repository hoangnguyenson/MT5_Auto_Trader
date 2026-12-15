import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';
import { getDatabaseEnv } from '../config/env.ts';
import { buildPgConnectionConfig } from './connection_options.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const MIGRATIONS_DIR = path.join(__dirname, 'migrations');
const DOWN_MIGRATIONS_DIR = path.join(MIGRATIONS_DIR, 'down');

export interface AppliedMigrationRecord {
  filename: string;
  checksumSha256: string;
  appliedAt: Date;
}

export async function runMigrations(
  migrationDatabaseUrl?: string,
  envOverride?: NodeJS.ProcessEnv,
): Promise<{
  applied: string[];
  skipped: string[];
}> {
  const url = migrationDatabaseUrl ?? getDatabaseEnv().migrationDatabaseUrl;
  if (!url) {
    throw new Error('Missing MIGRATION_DATABASE_URL required to execute database migrations.');
  }
  const client = new pg.Client(buildPgConnectionConfig(url, envOverride ?? process.env));
  await client.connect();

  const applied: string[] = [];
  const skipped: string[] = [];

  try {
    await client.query(`
      CREATE TABLE IF NOT EXISTS public.schema_migrations (
        filename VARCHAR(160) PRIMARY KEY,
        checksum_sha256 CHAR(64) NOT NULL,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
      );
    `);

    const files = fs
      .readdirSync(MIGRATIONS_DIR)
      .filter((f) => f.endsWith('.sql'))
      .sort((a, b) => a.localeCompare(b));

    for (const filename of files) {
      const fullPath = path.join(MIGRATIONS_DIR, filename);
      const sqlContent = fs.readFileSync(fullPath, 'utf8');
      const checksum = crypto.createHash('sha256').update(sqlContent, 'utf8').digest('hex');

      await client.query('BEGIN');
      try {
        await client.query('SELECT pg_catalog.pg_advisory_xact_lock(2026121199)');

        const existing = await client.query<{ checksum_sha256: string }>(
          'SELECT checksum_sha256 FROM public.schema_migrations WHERE filename = $1',
          [filename],
        );

        if (existing.rowCount && existing.rows[0]) {
          if (existing.rows[0].checksum_sha256.trim() !== checksum) {
            throw new Error(
              `Migration checksum drift detected for ${filename}: expected ${existing.rows[0].checksum_sha256.trim()}, got ${checksum}`,
            );
          }
          skipped.push(filename);
          await client.query('COMMIT');
          continue;
        }

        await client.query(sqlContent);
        await client.query(
          'INSERT INTO public.schema_migrations (filename, checksum_sha256) VALUES ($1, $2)',
          [filename, checksum],
        );
        await client.query('COMMIT');
        applied.push(filename);
      } catch (err) {
        await client.query('ROLLBACK');
        throw err;
      }
    }

    // Lock down schema_migrations permissions after 0002 has run
    await client.query('REVOKE ALL ON TABLE public.schema_migrations FROM PUBLIC, app_login;');
    await client.query('GRANT SELECT ON TABLE public.schema_migrations TO app_rw;');

    return { applied, skipped };
  } finally {
    await client.end();
  }
}

/**
 * Executes `down/*.down.sql` in reverse order strictly against `_test` databases.
 */
export async function rollbackAllMigrationsForTest(testMigrationDatabaseUrl: string): Promise<void> {
  const parsed = new URL(testMigrationDatabaseUrl);
  const dbName = parsed.pathname.replace(/^\//, '');
  if (!dbName.endsWith('_test')) {
    throw new Error(
      `Refusing destructive rollback on non-test database "${dbName}". Must end with "_test".`,
    );
  }

  const client = new pg.Client({ connectionString: testMigrationDatabaseUrl });
  await client.connect();
  try {
    const downFiles = fs
      .readdirSync(DOWN_MIGRATIONS_DIR)
      .filter((f) => f.endsWith('.down.sql'))
      .sort((a, b) => b.localeCompare(a));

    await client.query('BEGIN');
    try {
      for (const file of downFiles) {
        const sqlContent = fs.readFileSync(path.join(DOWN_MIGRATIONS_DIR, file), 'utf8');
        await client.query(sqlContent);
      }
      await client.query('DROP TABLE IF EXISTS public.schema_migrations;');
      await client.query('COMMIT');
    } catch (err) {
      await client.query('ROLLBACK');
      throw err;
    }
  } finally {
    await client.end();
  }
}
