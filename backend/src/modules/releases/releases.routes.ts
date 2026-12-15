import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Router } from 'express';
import pg from 'pg';
import { AppError, asyncHandler } from '../../common/errors.ts';
import { rateLimitMiddleware } from '../../common/rate_limit.ts';
import { withLookupBootstrapContext } from '../../db/client.ts';
import { getServerEd25519PublicKeyPem } from '../../security/crypto.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_LOCAL_INSTALLER_PATH = path.resolve(
  __dirname,
  '../../../../Output_Installer/Setup_Apex_Sniper_VIP.exe',
);

interface CachedLocalBinaryInfo {
  mtimeMs: number;
  sizeBytes: number;
  sha256Checksum: string;
}

let cachedBinaryInfo: CachedLocalBinaryInfo | null = null;
let inflightHashPromise: Promise<CachedLocalBinaryInfo | null> | null = null;

function resolveLocalInstallerPath(): string {
  const custom = process.env.LOCAL_INSTALLER_PATH?.trim();
  return custom ? path.resolve(custom) : DEFAULT_LOCAL_INSTALLER_PATH;
}

function isSafeHttpsUrl(rawUrl: string | undefined | null): rawUrl is string {
  if (!rawUrl) return false;
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

async function computeFileSha256Stream(filePath: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha256');
    const stream = fs.createReadStream(filePath);
    stream.on('data', (chunk) => hash.update(chunk));
    stream.on('error', reject);
    stream.on('end', () => resolve(hash.digest('hex')));
  });
}

async function inspectLocalInstallerBinaryAsync(): Promise<CachedLocalBinaryInfo | null> {
  const installerPath = resolveLocalInstallerPath();
  let stat: fs.Stats;
  try {
    stat = await fs.promises.stat(installerPath);
  } catch {
    return null;
  }
  if (!stat.isFile()) {
    return null;
  }
  if (cachedBinaryInfo && cachedBinaryInfo.mtimeMs === stat.mtimeMs) {
    return cachedBinaryInfo;
  }
  if (inflightHashPromise) {
    return inflightHashPromise;
  }

  inflightHashPromise = (async () => {
    try {
      const sha256 = await computeFileSha256Stream(installerPath);
      const info: CachedLocalBinaryInfo = {
        mtimeMs: stat.mtimeMs,
        sizeBytes: stat.size,
        sha256Checksum: sha256,
      };
      cachedBinaryInfo = info;
      return info;
    } finally {
      inflightHashPromise = null;
    }
  })();

  return inflightHashPromise;
}

async function fetchActiveDbRelease(pool: pg.Pool) {
  return withLookupBootstrapContext(pool, async ({ client }) => {
    const rows = await client.query<{
      version: string;
      min_protocol_version: number;
      download_url: string;
      sha256_checksum: string;
      size_bytes: string;
      ed25519_signature: string;
      release_notes: string;
      is_mandatory: boolean;
      published_at: Date;
    }>(
      `SELECT version, min_protocol_version, download_url, btrim(sha256_checksum) AS sha256_checksum,
              size_bytes, ed25519_signature, release_notes, is_mandatory, published_at
         FROM public.agent_releases
        WHERE is_active = TRUE
        ORDER BY published_at DESC
        LIMIT 1`,
    );
    return rows.rows[0] ?? null;
  });
}

export function createReleasesRouter(pool: pg.Pool): Router {
  const router = Router();

  router.get(
    '/latest',
    rateLimitMiddleware({ scope: 'releases:latest:ip', maxRequests: 120, windowMs: 60_000 }),
    asyncHandler(async (_req, res) => {
      const [dbRelease, localBinary] = await Promise.all([
        fetchActiveDbRelease(pool),
        inspectLocalInstallerBinaryAsync(),
      ]);

      const sizeBytes = dbRelease
        ? Number(dbRelease.size_bytes)
        : (localBinary?.sizeBytes ?? 1_661_952);
      const sizeMb = `${(sizeBytes / (1024 * 1024)).toFixed(2)} MB`;
      const leaseKey = getServerEd25519PublicKeyPem();

      const resolvedDownloadUrl =
        dbRelease &&
        (isSafeHttpsUrl(dbRelease.download_url) ||
          dbRelease.download_url === '/api/v1/releases/download-installer')
          ? dbRelease.download_url
          : isSafeHttpsUrl(process.env.INSTALLER_CDN_URL?.trim())
            ? process.env.INSTALLER_CDN_URL!.trim()
            : '/api/v1/releases/download-installer';

      res.status(200).json({
        ok: true,
        data: {
          fileName: 'Setup_Apex_Sniper_VIP.exe',
          version: dbRelease?.version ?? '3.0.0',
          minProtocolVersion: dbRelease?.min_protocol_version ?? 1,
          sizeBytes,
          sizeMb,
          sha256Checksum: dbRelease?.sha256_checksum ?? localBinary?.sha256Checksum ?? null,
          ed25519Signature: dbRelease?.ed25519_signature ?? null,
          isMandatory: dbRelease?.is_mandatory ?? false,
          minSpecs:
            'Windows 10/11 64-bit • RAM ≥ 4 GB • Ổ trống ≥ 1.5 GB • Kết nối HTTPS Outbound',
          downloadUrl: resolvedDownloadUrl,
          releaseNotes:
            dbRelease?.release_notes ??
            'MT5 Execution Agent v3.0 — Ed25519 Signed Leases, DPAPI Local State & Prop-Firm Shield.',
          leaseEd25519KeyId: leaseKey.kid,
          leaseEd25519PublicKeyPem: leaseKey.publicKeyPem,
          localBinaryAvailable: localBinary !== null,
        },
      });
    }),
  );

  router.get(
    '/download-installer',
    rateLimitMiddleware({ scope: 'releases:download:ip', maxRequests: 30, windowMs: 60_000 }),
    asyncHandler(async (_req, res) => {
      const dbRelease = await fetchActiveDbRelease(pool);
      if (dbRelease && isSafeHttpsUrl(dbRelease.download_url)) {
        res.redirect(302, dbRelease.download_url);
        return;
      }

      const cdnUrl = process.env.INSTALLER_CDN_URL?.trim();
      if (isSafeHttpsUrl(cdnUrl)) {
        res.redirect(302, cdnUrl);
        return;
      }

      const installerPath = resolveLocalInstallerPath();
      const binaryInfo = await inspectLocalInstallerBinaryAsync();
      if (!binaryInfo) {
        throw new AppError(
          404,
          'INSTALLER_BINARY_NOT_PRESENT',
          'Desktop installer binary is not staged on this server; configure INSTALLER_CDN_URL or publish an https:// agent release.',
        );
      }

      res.setHeader('X-Content-Sha256', binaryInfo.sha256Checksum);
      res.download(installerPath, 'Setup_Apex_Sniper_VIP.exe');
    }),
  );

  return router;
}
