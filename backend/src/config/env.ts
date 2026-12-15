import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const BACKEND_ROOT = path.resolve(__dirname, '..', '..');
export const WORKSPACE_ROOT = path.resolve(BACKEND_ROOT, '..');

let envLoaded = false;

export function loadBackendEnv(): void {
  if (envLoaded) return;
  envLoaded = true;

  const candidates = [
    path.join(BACKEND_ROOT, '.env.local'),
    path.join(BACKEND_ROOT, '.env'),
  ];

  for (const filePath of candidates) {
    if (!fs.existsSync(filePath)) continue;
    const raw = fs.readFileSync(filePath, 'utf8');
    for (const line of raw.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith('#')) continue;
      const eqIdx = trimmed.indexOf('=');
      if (eqIdx <= 0) continue;
      const key = trimmed.slice(0, eqIdx).trim();
      let val = trimmed.slice(eqIdx + 1).trim();
      if (
        (val.startsWith('"') && val.endsWith('"')) ||
        (val.startsWith("'") && val.endsWith("'"))
      ) {
        val = val.slice(1, -1).replace(/\\n/g, '\n');
      }
      if (process.env[key] === undefined) {
        process.env[key] = val;
      }
    }
  }
}

export interface DatabaseEnvConfig {
  nodeEnv: string;
  migrationDatabaseUrl: string;
  appDatabaseUrl: string;
  testMigrationDatabaseUrl: string;
  testAppDatabaseUrl: string;
  poolMax: number;
}

export function getDatabaseEnv(): DatabaseEnvConfig {
  loadBackendEnv();
  const nodeEnv = process.env.NODE_ENV ?? 'development';
  const migrationDatabaseUrl = process.env.MIGRATION_DATABASE_URL ?? '';
  const appDatabaseUrl = process.env.DATABASE_URL ?? '';
  const testMigrationDatabaseUrl =
    process.env.TEST_MIGRATION_DATABASE_URL ??
    (migrationDatabaseUrl
      ? migrationDatabaseUrl.replace(/\/([^/?]+)(\?|$)/, '/$1_test$2')
      : '');
  const testAppDatabaseUrl =
    process.env.TEST_DATABASE_URL ??
    (appDatabaseUrl
      ? appDatabaseUrl.replace(/\/([^/?]+)(\?|$)/, '/$1_test$2')
      : '');

  if (!appDatabaseUrl) {
    throw new Error(
      'Missing DATABASE_URL. Run `npm run db:pg:ensure` in local dev or configure environment variables.',
    );
  }

  return {
    nodeEnv,
    migrationDatabaseUrl,
    appDatabaseUrl,
    testMigrationDatabaseUrl,
    testAppDatabaseUrl,
    poolMax: Number.parseInt(process.env.DB_POOL_MAX ?? '20', 10) || 20,
  };
}
