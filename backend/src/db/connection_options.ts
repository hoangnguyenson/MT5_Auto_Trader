import pg from 'pg';

function decodePemIfBase64(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed.includes('-----BEGIN')) {
    return trimmed.replace(/\\n/g, '\n');
  }
  return Buffer.from(trimmed, 'base64').toString('utf8');
}

/**
 * Builds `pg.ClientConfig` / `pg.PoolConfig` compatible with:
 * 1. Local & internal WireGuard/Docker networks (`127.0.0.1`, `postgres`, `*.railway.internal`)
 * 2. Railway TCP Proxy & Managed Cloud PostgreSQL TLS (`DATABASE_SSL`, `DATABASE_CA_CERT`, `?sslmode=...`)
 */
export function buildPgConnectionConfig(
  connectionString: string,
  env: NodeJS.ProcessEnv = process.env,
): { connectionString: string; ssl?: pg.ConnectionConfig['ssl'] } {
  let parsed: URL;
  try {
    parsed = new URL(connectionString);
  } catch {
    return { connectionString };
  }

  const urlSslMode = (parsed.searchParams.get('sslmode') ?? '').trim().toLowerCase();
  const envSslMode = (env.DATABASE_SSL ?? env.PGSSLMODE ?? '').trim().toLowerCase();
  const effectiveMode = envSslMode || urlSslMode;

  if (!effectiveMode || effectiveMode === 'disable' || effectiveMode === 'false' || effectiveMode === '0') {
    return { connectionString };
  }

  const caRaw = (env.DATABASE_CA_CERT ?? '').trim();
  const explicitRejectUnauth = (env.DATABASE_SSL_REJECT_UNAUTHORIZED ?? '').trim().toLowerCase();

  let rejectUnauthorized = true;
  if (
    explicitRejectUnauth === 'true' ||
    explicitRejectUnauth === '1' ||
    effectiveMode === 'verify-ca' ||
    effectiveMode === 'verify-full'
  ) {
    rejectUnauthorized = true;
  } else if (
    effectiveMode === 'no-verify' ||
    explicitRejectUnauth === 'false' ||
    explicitRejectUnauth === '0'
  ) {
    rejectUnauthorized = false;
  } else if (
    (effectiveMode === 'require' || effectiveMode === 'true' || effectiveMode === '1') &&
    !caRaw &&
    Boolean(env.RAILWAY_ENVIRONMENT || env.RAILWAY_PROJECT_ID)
  ) {
    // Railway managed Postgres self-signed certificates when connecting over public proxy with sslmode=require
    rejectUnauthorized = false;
  }

  // Strip sslmode from connectionString when supplying an explicit `ssl` object so pg-connection-string
  // does not overwrite `rejectUnauthorized` with its own default.
  if (parsed.searchParams.has('sslmode')) {
    parsed.searchParams.delete('sslmode');
  }

  return {
    connectionString: parsed.toString(),
    ssl: caRaw
      ? {
          rejectUnauthorized: true,
          ca: decodePemIfBase64(caRaw),
        }
      : {
          rejectUnauthorized,
        },
  };
}
