import crypto from 'node:crypto';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import pg from 'pg';
import { BACKEND_ROOT, WORKSPACE_ROOT, loadBackendEnv } from '../src/config/env.ts';

const PG_HOST = '127.0.0.1';
const PG_PORT = 55432;
const PG_BIN_DIR = path.join(WORKSPACE_ROOT, '.tools', 'pgsql16', 'bin');
const PG_DATA_DIR = path.join(WORKSPACE_ROOT, '.pgdata-pg16');
const ENV_LOCAL_PATH = path.join(BACKEND_ROOT, '.env.local');

function checkTcpOpen(host: string, port: number, timeoutMs = 1000): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = new net.Socket();
    let settled = false;
    const finish = (ok: boolean) => {
      if (settled) return;
      settled = true;
      socket.destroy();
      resolve(ok);
    };
    socket.setTimeout(timeoutMs);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
    socket.connect(port, host);
  });
}

function ensureEnvLocalCredentials(): { migratorPassword: string; appLoginPassword: string } {
  loadBackendEnv();
  if (process.env.MIGRATION_DATABASE_URL && process.env.DATABASE_URL) {
    const migUrl = new URL(process.env.MIGRATION_DATABASE_URL);
    const appUrl = new URL(process.env.DATABASE_URL);
    if (
      migUrl.password &&
      appUrl.password &&
      !migUrl.password.includes('CHANGE_ME') &&
      !appUrl.password.includes('CHANGE_ME')
    ) {
      return {
        migratorPassword: decodeURIComponent(migUrl.password),
        appLoginPassword: decodeURIComponent(appUrl.password),
      };
    }
  }

  const migratorPassword = crypto.randomBytes(24).toString('hex');
  const appLoginPassword = crypto.randomBytes(24).toString('hex');
  const jwtPair = crypto.generateKeyPairSync('ed25519');
  const leasePair = crypto.generateKeyPairSync('ed25519');
  const totpAesKeyHex = crypto.randomBytes(32).toString('hex');
  const sandboxWebhookSecret = crypto.randomBytes(32).toString('hex');

  const encodePem = (pem: string) => pem.trim().replace(/\r?\n/g, '\\n');
  const jwtPriv = encodePem(jwtPair.privateKey.export({ type: 'pkcs8', format: 'pem' }).toString());
  const jwtPub = encodePem(jwtPair.publicKey.export({ type: 'spki', format: 'pem' }).toString());
  const leasePriv = encodePem(
    leasePair.privateKey.export({ type: 'pkcs8', format: 'pem' }).toString(),
  );
  const leasePub = encodePem(leasePair.publicKey.export({ type: 'spki', format: 'pem' }).toString());

  const content = [
    '# Auto-generated gitignored local development secrets (NEVER committed)',
    'NODE_ENV=development',
    'PORT=4000',
    'FRONTEND_ORIGINS=http://localhost:5173,http://127.0.0.1:5173',
    `MIGRATION_DATABASE_URL=postgresql://app_migrator:${migratorPassword}@${PG_HOST}:${PG_PORT}/mt5_saas`,
    `DATABASE_URL=postgresql://app_login:${appLoginPassword}@${PG_HOST}:${PG_PORT}/mt5_saas`,
    `TEST_MIGRATION_DATABASE_URL=postgresql://app_migrator:${migratorPassword}@${PG_HOST}:${PG_PORT}/mt5_saas_test`,
    `TEST_DATABASE_URL=postgresql://app_login:${appLoginPassword}@${PG_HOST}:${PG_PORT}/mt5_saas_test`,
    'DB_POOL_MAX=20',
    `JWT_ED25519_PRIVATE_KEY_PEM="${jwtPriv}"`,
    `JWT_ED25519_PUBLIC_KEY_PEM="${jwtPub}"`,
    `LEASE_ED25519_PRIVATE_KEY_PEM="${leasePriv}"`,
    `LEASE_ED25519_PUBLIC_KEY_PEM="${leasePub}"`,
    'LEASE_KEY_ID=lease-ed25519-local-v1',
    `TOTP_AES256_KEY_HEX=${totpAesKeyHex}`,
    `SANDBOX_SIM_WEBHOOK_SECRET=${sandboxWebhookSecret}`,
    `STRIPE_WEBHOOK_SECRET=whsec_${crypto.randomBytes(24).toString('hex')}`,
    `MOMO_SECRET_KEY=${crypto.randomBytes(24).toString('hex')}`,
    `VNPAY_HASH_SECRET=${crypto.randomBytes(24).toString('hex')}`,
    `SEPAY_WEBHOOK_SECRET=${crypto.randomBytes(24).toString('hex')}`,
    '',
  ].join('\n');

  fs.writeFileSync(ENV_LOCAL_PATH, content, { encoding: 'utf8', mode: 0o600 });
  process.env.MIGRATION_DATABASE_URL = `postgresql://app_migrator:${migratorPassword}@${PG_HOST}:${PG_PORT}/mt5_saas`;
  process.env.DATABASE_URL = `postgresql://app_login:${appLoginPassword}@${PG_HOST}:${PG_PORT}/mt5_saas`;
  process.env.TEST_MIGRATION_DATABASE_URL = `postgresql://app_migrator:${migratorPassword}@${PG_HOST}:${PG_PORT}/mt5_saas_test`;
  process.env.TEST_DATABASE_URL = `postgresql://app_login:${appLoginPassword}@${PG_HOST}:${PG_PORT}/mt5_saas_test`;

  return { migratorPassword, appLoginPassword };
}

function quoteLiteral(val: string): string {
  return `'${val.replace(/'/g, "''")}'`;
}

export async function ensureLocalPg16(): Promise<void> {
  if (
    process.env.SKIP_LOCAL_PG16_AUTOSTART === '1' ||
    process.env.NODE_ENV === 'production' ||
    process.platform !== 'win32'
  ) {
    return;
  }
  let running = await checkTcpOpen(PG_HOST, PG_PORT);
  if (!running) {
    const pgCtl = path.join(PG_BIN_DIR, 'pg_ctl.exe');
    const logFile = path.join(PG_DATA_DIR, 'pg16.log');
    if (!fs.existsSync(pgCtl)) {
      throw new Error(`PostgreSQL 16 binary not found at ${pgCtl}`);
    }
    const res = spawnSync(
      pgCtl,
      ['-D', PG_DATA_DIR, '-l', logFile, '-o', `-p ${PG_PORT} -h ${PG_HOST}`, 'start'],
      { encoding: 'utf8' },
    );
    if (res.status !== 0) {
      throw new Error(`pg_ctl start failed: ${res.stdout}\n${res.stderr}`);
    }
    for (let i = 0; i < 20; i += 1) {
      running = await checkTcpOpen(PG_HOST, PG_PORT);
      if (running) break;
      await new Promise((r) => setTimeout(r, 250));
    }
    if (!running) {
      throw new Error(`PostgreSQL 16 failed to listen on ${PG_HOST}:${PG_PORT}`);
    }
  }

  const { migratorPassword, appLoginPassword } = ensureEnvLocalCredentials();

  const superClient = new pg.Client({
    host: PG_HOST,
    port: PG_PORT,
    user: 'postgres',
    database: 'postgres',
  });
  await superClient.connect();
  try {
    await superClient.query(`
      DO $$
      BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_migrator') THEN
          EXECUTE 'CREATE ROLE app_migrator LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD ' || ${quoteLiteral(quoteLiteral(migratorPassword))};
        ELSE
          EXECUTE 'ALTER ROLE app_migrator LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD ' || ${quoteLiteral(quoteLiteral(migratorPassword))};
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_rw') THEN
          CREATE ROLE app_rw NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
        ELSE
          ALTER ROLE app_rw NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_login') THEN
          EXECUTE 'CREATE ROLE app_login LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD ' || ${quoteLiteral(quoteLiteral(appLoginPassword))};
        ELSE
          EXECUTE 'ALTER ROLE app_login LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD ' || ${quoteLiteral(quoteLiteral(appLoginPassword))};
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_audit_definer') THEN
          CREATE ROLE app_audit_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS;
        ELSE
          ALTER ROLE app_audit_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS;
        END IF;

        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_lookup_definer') THEN
          CREATE ROLE app_lookup_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS;
        ELSE
          ALTER ROLE app_lookup_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS;
        END IF;
      END
      $$;
    `);

    await superClient.query('GRANT app_rw TO app_login;');
    await superClient.query('GRANT app_audit_definer TO app_migrator;');
    await superClient.query('GRANT app_lookup_definer TO app_migrator;');

    for (const dbName of ['mt5_saas', 'mt5_saas_test']) {
      const exists = await superClient.query(
        'SELECT 1 FROM pg_database WHERE datname = $1',
        [dbName],
      );
      if (exists.rowCount === 0) {
        await superClient.query(`CREATE DATABASE ${dbName} OWNER app_migrator ENCODING 'UTF8';`);
      } else {
        await superClient.query(`ALTER DATABASE ${dbName} OWNER TO app_migrator;`);
      }

      const dbClient = new pg.Client({
        host: PG_HOST,
        port: PG_PORT,
        user: 'postgres',
        database: dbName,
      });
      await dbClient.connect();
      try {
        await dbClient.query('CREATE EXTENSION IF NOT EXISTS pgcrypto;');
        await dbClient.query('ALTER SCHEMA public OWNER TO app_migrator;');
        await dbClient.query('REVOKE ALL ON SCHEMA public FROM PUBLIC;');
        await dbClient.query('GRANT ALL ON SCHEMA public TO app_migrator;');
        await dbClient.query('GRANT USAGE ON SCHEMA public TO app_rw;');
      } finally {
        await dbClient.end();
      }
    }
  } finally {
    await superClient.end();
  }
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]).toLowerCase() ===
    path.resolve(BACKEND_ROOT, 'scripts', 'ensure_local_pg16.ts').toLowerCase();

if (isMain) {
  ensureLocalPg16()
    .then(() => {
      console.log(
        `[pg16] Ready on ${PG_HOST}:${PG_PORT} (databases: mt5_saas, mt5_saas_test; roles: app_migrator, app_login -> app_rw, app_audit_definer, app_lookup_definer; extension: pgcrypto)`,
      );
    })
    .catch((err: unknown) => {
      console.error('[pg16] Bootstrap error:', err instanceof Error ? err.message : String(err));
      process.exit(1);
    });
}
