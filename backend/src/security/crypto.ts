import crypto from 'node:crypto';
import { hash as argon2Hash, verify as argon2Verify } from '@node-rs/argon2';
import { loadBackendEnv } from '../config/env.ts';
import { AppError } from '../common/errors.ts';

const ARGON2_OPTIONS = {
  // OWASP recommended Argon2id parameters: 64 MiB memory, 3 iterations, 1 lane
  memoryCost: 65_536,
  timeCost: 3,
  parallelism: 1,
} as const;

let cachedDummyHashPromise: Promise<string> | null = null;

export async function hashPasswordArgon2id(plainPassword: string): Promise<string> {
  return argon2Hash(plainPassword, ARGON2_OPTIONS);
}

export async function verifyPasswordArgon2id(
  passwordHash: string,
  plainPassword: string,
): Promise<boolean> {
  try {
    return await argon2Verify(passwordHash, plainPassword);
  } catch {
    return false;
  }
}

export async function verifyDummyPasswordArgon2id(plainPassword: string): Promise<void> {
  if (!cachedDummyHashPromise) {
    cachedDummyHashPromise = hashPasswordArgon2id('DummyConstantTimeMitigation#2026!');
  }
  const dummyHash = await cachedDummyHashPromise;
  await verifyPasswordArgon2id(dummyHash, plainPassword);
}

export function sha256Hex(input: string | Buffer): string {
  return crypto.createHash('sha256').update(input).digest('hex');
}

export function generateOpaqueToken(byteLength = 32): string {
  return crypto.randomBytes(byteLength).toString('base64url');
}

export function constantTimeEqualStr(a: string, b: string): boolean {
  const bufA = Buffer.from(a, 'utf8');
  const bufB = Buffer.from(b, 'utf8');
  if (bufA.length !== bufB.length) {
    return false;
  }
  return crypto.timingSafeEqual(bufA, bufB);
}

// ----------------------------------------------------------------------------
// Ed25519 JWT Signing & Verification (RFC 8032 EdDSA)
// ----------------------------------------------------------------------------

export interface AccessJwtClaims {
  iss: 'apex-sniper-saas';
  aud: 'web-api';
  sub: string;
  sid: string;
  roles: string[];
  mfa: boolean;
  ver: number;
  jti: string;
  iat: number;
  exp: number;
}

let cachedEd25519Keys: {
  privateKey: crypto.KeyObject;
  publicKey: crypto.KeyObject;
  kid: string;
} | null = null;

function getJwtEd25519Keys() {
  if (cachedEd25519Keys) return cachedEd25519Keys;
  loadBackendEnv();

  const privPem = process.env.JWT_ED25519_PRIVATE_KEY_PEM;
  const pubPem = process.env.JWT_ED25519_PUBLIC_KEY_PEM;

  if (!privPem || !pubPem) {
    if (process.env.NODE_ENV === 'production') {
      throw new Error('FATAL: JWT_ED25519_PRIVATE_KEY_PEM and JWT_ED25519_PUBLIC_KEY_PEM are required in production');
    }
    const ephemeral = crypto.generateKeyPairSync('ed25519');
    cachedEd25519Keys = {
      privateKey: ephemeral.privateKey,
      publicKey: ephemeral.publicKey,
      kid: 'jwt-ed25519-ephemeral',
    };
    return cachedEd25519Keys;
  }

  cachedEd25519Keys = {
    privateKey: crypto.createPrivateKey(privPem),
    publicKey: crypto.createPublicKey(pubPem),
    kid: process.env.JWT_KEY_ID ?? 'jwt-ed25519-v1',
  };
  return cachedEd25519Keys;
}

export function signAccessJwt(params: {
  userId: string;
  sessionId: string;
  roles: string[];
  mfaVerified: boolean;
  entitlementVersion: number;
  ttlSeconds?: number;
  nowEpochSec?: number;
}): { token: string; expiresAt: Date } {
  const { privateKey, kid } = getJwtEd25519Keys();
  const now = params.nowEpochSec ?? Math.floor(Date.now() / 1000);
  const ttl = params.ttlSeconds ?? 900; // 15 minutes
  const exp = now + ttl;

  const header = { alg: 'EdDSA', typ: 'JWT', kid };
  const payload: AccessJwtClaims = {
    iss: 'apex-sniper-saas',
    aud: 'web-api',
    sub: params.userId,
    sid: params.sessionId,
    roles: params.roles,
    mfa: params.mfaVerified,
    ver: params.entitlementVersion,
    jti: crypto.randomUUID(),
    iat: now,
    exp,
  };

  const encodedHeader = Buffer.from(JSON.stringify(header), 'utf8').toString('base64url');
  const encodedPayload = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url');
  const signingInput = `${encodedHeader}.${encodedPayload}`;
  const sig = crypto.sign(null, Buffer.from(signingInput, 'utf8'), privateKey).toString('base64url');

  return {
    token: `${signingInput}.${sig}`,
    expiresAt: new Date(exp * 1000),
  };
}

export function verifyAccessJwt(token: string, nowEpochSec = Math.floor(Date.now() / 1000)): AccessJwtClaims {
  const parts = token.split('.');
  if (parts.length !== 3) {
    throw new AppError(401, 'INVALID_ACCESS_TOKEN', 'Malformed authorization token.');
  }
  const [encodedHeader, encodedPayload, encodedSig] = parts as [string, string, string];
  const { publicKey } = getJwtEd25519Keys();

  let headerObj: { alg?: string; typ?: string };
  let claims: AccessJwtClaims;
  try {
    headerObj = JSON.parse(Buffer.from(encodedHeader, 'base64url').toString('utf8')) as {
      alg?: string;
      typ?: string;
    };
    claims = JSON.parse(Buffer.from(encodedPayload, 'base64url').toString('utf8')) as AccessJwtClaims;
  } catch {
    throw new AppError(401, 'INVALID_ACCESS_TOKEN', 'Invalid authorization token encoding.');
  }

  if (headerObj.alg !== 'EdDSA') {
    throw new AppError(401, 'INVALID_ACCESS_TOKEN', 'Unsupported token signing algorithm.');
  }

  const signingInput = Buffer.from(`${encodedHeader}.${encodedPayload}`, 'utf8');
  const sigBuf = Buffer.from(encodedSig, 'base64url');
  const validSig = crypto.verify(null, signingInput, publicKey, sigBuf);
  if (!validSig) {
    throw new AppError(401, 'INVALID_ACCESS_TOKEN', 'Invalid authorization token signature.');
  }

  if (claims.iss !== 'apex-sniper-saas' || claims.aud !== 'web-api') {
    throw new AppError(401, 'INVALID_ACCESS_TOKEN', 'Invalid token issuer or audience.');
  }

  if (typeof claims.exp !== 'number' || claims.exp <= nowEpochSec) {
    throw new AppError(401, 'ACCESS_TOKEN_EXPIRED', 'Access token has expired.');
  }

  return claims;
}

// ----------------------------------------------------------------------------
// Ed25519 Device Access JWTs, Signed Entitlement Leases & Device PoP Signatures
// ----------------------------------------------------------------------------

export type AgentJwtAudience = 'mt5-agent' | 'commodity-agent';

export interface DeviceAccessJwtClaims {
  iss: 'apex-sniper-saas';
  aud: AgentJwtAudience;
  sub: string;
  did: string;
  sid: string;
  lic: string;
  ver: number;
  jti: string;
  iat: number;
  exp: number;
}

export interface CommodityLeaseClaims {
  enabled: boolean;
  allowPaper: boolean;
  allowDemo: boolean;
  allowLive: boolean;
  maxCommodityAccounts: number;
  allowedCapitalTiers: string[];
  allowedProductGroups: string[];
}

export interface EntitlementLeasePayload {
  leaseId: string;
  iss: 'apex-sniper-saas';
  userId: string;
  licenseId: string;
  licenseCode: string;
  deviceId: string;
  entitlementVersion: number;
  effectiveStatus: string;
  canExecuteNewTrades: boolean;
  allowDemoMt5: boolean;
  allowRealMt5: boolean;
  maxDemoMt5Accounts: number;
  maxRealMt5Accounts: number;
  maxActivatedDevices: number;
  maxExecutionAgents: number;
  maxLotSize: string | null;
  allowedStrategies: string[];
  allowedCategories: string[];
  allowAi18d: boolean;
  allowPropFirmShield: boolean;
  commodity?: CommodityLeaseClaims;
  issuedAt: string;
  leaseExpiresAt: string;
  offlineGraceExpiresAt: string;
}

export interface CommodityRiskPolicyPayload {
  policyId: string;
  iss: 'apex-sniper-saas';
  userId: string;
  accountId: string;
  policyVersion: number;
  accountMode: 'PAPER' | 'DEMO' | 'LIVE';
  liveTradingApproved: boolean;
  killSwitchLatched: boolean;
  assignedCapitalTier:
    | 'TIER_1_NANO_UNDER_200M'
    | 'TIER_2_MICRO_MINI_200M_500M'
    | 'TIER_3_BESPOKE_OVER_500M';
  tierRules: {
    tier1MaxEquityVnd: string;
    tier2MaxEquityVnd: string;
    hysteresisBufferVnd: string;
    allowedProductGroups: string[];
    dynamicNanoDownshiftEnabled: boolean;
    maxSingleContractMarginPct: string;
    requiresAdvisorApproval: boolean;
  };
  riskLimits: {
    riskPerTradePct: string;
    dailyLossLimitPct: string;
    maxDrawdownPct: string;
    maxSimultaneousPositions: number;
    maxExposurePerInstrumentPct: string;
    maxConcurrentOrders: number;
    maxPriceDeviationTicks: number;
    maxQuoteAgeMs: number;
    preFndCutoffHours: number;
  };
  advisoryMandate: {
    profileVersion: number;
    approvedSymbols: string[];
    maxLotsPerSymbol: Record<string, number>;
    advisorApproved: boolean;
    customerConfirmed: boolean;
    customerConfirmedAt: string | null;
    checksumSha256: string;
  } | null;
  issuedAt: string;
  expiresAt: string;
}

export interface SignedCommodityRiskPolicy {
  kid: string;
  alg: 'EdDSA';
  payloadBase64Url: string;
  signatureBase64Url: string;
  payload: CommodityRiskPolicyPayload;
}

export interface SignedEntitlementLease {
  kid: string;
  alg: 'EdDSA';
  payloadBase64Url: string;
  signatureBase64Url: string;
  payload: EntitlementLeasePayload;
}

let cachedLeaseEd25519Keys: {
  privateKey: crypto.KeyObject;
  publicKey: crypto.KeyObject;
  kid: string;
} | null = null;

function getLeaseEd25519Keys() {
  if (cachedLeaseEd25519Keys) return cachedLeaseEd25519Keys;
  loadBackendEnv();

  const privPem = process.env.LEASE_ED25519_PRIVATE_KEY_PEM;
  const pubPem = process.env.LEASE_ED25519_PUBLIC_KEY_PEM;

  if (!privPem || !pubPem) {
    if (process.env.NODE_ENV === 'production') {
      throw new Error(
        'FATAL: LEASE_ED25519_PRIVATE_KEY_PEM and LEASE_ED25519_PUBLIC_KEY_PEM are required in production',
      );
    }
    const ephemeral = crypto.generateKeyPairSync('ed25519');
    cachedLeaseEd25519Keys = {
      privateKey: ephemeral.privateKey,
      publicKey: ephemeral.publicKey,
      kid: 'lease-ed25519-ephemeral',
    };
    return cachedLeaseEd25519Keys;
  }

  cachedLeaseEd25519Keys = {
    privateKey: crypto.createPrivateKey(privPem),
    publicKey: crypto.createPublicKey(pubPem),
    kid: process.env.LEASE_KEY_ID ?? 'lease-ed25519-v1',
  };
  return cachedLeaseEd25519Keys;
}

export function resetCachedCryptoKeysForTest(): void {
  cachedEd25519Keys = null;
  cachedLeaseEd25519Keys = null;
}

export function getServerEd25519PublicKeyPem(): { kid: string; publicKeyPem: string } {
  const { publicKey, kid } = getLeaseEd25519Keys();
  return {
    kid,
    publicKeyPem: publicKey.export({ type: 'spki', format: 'pem' }).toString(),
  };
}

export function signDeviceAccessJwt(params: {
  userId: string;
  deviceId: string;
  deviceSessionId: string;
  licenseId: string;
  entitlementVersion: number;
  audience?: AgentJwtAudience;
  ttlSeconds?: number;
  nowEpochSec?: number;
}): { token: string; expiresAt: Date } {
  const { privateKey, kid } = getJwtEd25519Keys();
  const now = params.nowEpochSec ?? Math.floor(Date.now() / 1000);
  const ttl = params.ttlSeconds ?? 900; // 15 minutes
  const exp = now + ttl;

  const header = { alg: 'EdDSA', typ: 'JWT', kid };
  const payload: DeviceAccessJwtClaims = {
    iss: 'apex-sniper-saas',
    aud: params.audience ?? 'mt5-agent',
    sub: params.userId,
    did: params.deviceId,
    sid: params.deviceSessionId,
    lic: params.licenseId,
    ver: params.entitlementVersion,
    jti: crypto.randomUUID(),
    iat: now,
    exp,
  };

  const encodedHeader = Buffer.from(JSON.stringify(header), 'utf8').toString('base64url');
  const encodedPayload = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url');
  const signingInput = `${encodedHeader}.${encodedPayload}`;
  const sig = crypto.sign(null, Buffer.from(signingInput, 'utf8'), privateKey).toString('base64url');

  return {
    token: `${signingInput}.${sig}`,
    expiresAt: new Date(exp * 1000),
  };
}

export function verifyDeviceAccessJwt(
  token: string,
  nowEpochSec = Math.floor(Date.now() / 1000),
  expectedAudience: AgentJwtAudience = 'mt5-agent',
): DeviceAccessJwtClaims {
  const parts = token.split('.');
  if (parts.length !== 3) {
    throw new AppError(401, 'INVALID_DEVICE_TOKEN', 'Malformed device authorization token.');
  }
  const [encodedHeader, encodedPayload, encodedSig] = parts as [string, string, string];
  const { publicKey } = getJwtEd25519Keys();

  let headerObj: { alg?: string };
  let claims: DeviceAccessJwtClaims;
  try {
    headerObj = JSON.parse(Buffer.from(encodedHeader, 'base64url').toString('utf8')) as {
      alg?: string;
    };
    claims = JSON.parse(
      Buffer.from(encodedPayload, 'base64url').toString('utf8'),
    ) as DeviceAccessJwtClaims;
  } catch {
    throw new AppError(401, 'INVALID_DEVICE_TOKEN', 'Invalid device token encoding.');
  }

  if (headerObj.alg !== 'EdDSA') {
    throw new AppError(401, 'INVALID_DEVICE_TOKEN', 'Unsupported device token signing algorithm.');
  }

  const signingInput = Buffer.from(`${encodedHeader}.${encodedPayload}`, 'utf8');
  const sigBuf = Buffer.from(encodedSig, 'base64url');
  if (!crypto.verify(null, signingInput, publicKey, sigBuf)) {
    throw new AppError(401, 'INVALID_DEVICE_TOKEN', 'Invalid device token signature.');
  }

  if (claims.iss !== 'apex-sniper-saas' || claims.aud !== expectedAudience) {
    throw new AppError(401, 'INVALID_DEVICE_TOKEN', 'Invalid device token issuer or audience.');
  }

  if (typeof claims.exp !== 'number' || claims.exp <= nowEpochSec) {
    throw new AppError(401, 'DEVICE_TOKEN_EXPIRED', 'Device access token has expired.');
  }

  return claims;
}

export function signCommodityRiskPolicy(
  payload: CommodityRiskPolicyPayload,
): SignedCommodityRiskPolicy {
  const { privateKey, kid } = getLeaseEd25519Keys();
  const payloadBase64Url = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url');
  const signatureBase64Url = crypto
    .sign(null, Buffer.from(`APEX-CMDTY-POLICY-V1.${payloadBase64Url}`, 'utf8'), privateKey)
    .toString('base64url');
  return {
    kid,
    alg: 'EdDSA',
    payloadBase64Url,
    signatureBase64Url,
    payload,
  };
}

export function verifyCommodityRiskPolicy(
  payloadBase64Url: string,
  signatureBase64Url: string,
): CommodityRiskPolicyPayload {
  const { publicKey } = getLeaseEd25519Keys();
  const ok = crypto.verify(
    null,
    Buffer.from(`APEX-CMDTY-POLICY-V1.${payloadBase64Url}`, 'utf8'),
    publicKey,
    Buffer.from(signatureBase64Url, 'base64url'),
  );
  if (!ok) {
    throw new AppError(
      401,
      'INVALID_COMMODITY_RISK_POLICY',
      'Commodity risk policy signature invalid.',
    );
  }
  return JSON.parse(
    Buffer.from(payloadBase64Url, 'base64url').toString('utf8'),
  ) as CommodityRiskPolicyPayload;
}

export function signEntitlementLease(payload: EntitlementLeasePayload): SignedEntitlementLease {
  const { privateKey, kid } = getLeaseEd25519Keys();
  const payloadBase64Url = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url');
  const signatureBase64Url = crypto
    .sign(null, Buffer.from(`APEX-LEASE-V1.${payloadBase64Url}`, 'utf8'), privateKey)
    .toString('base64url');
  return {
    kid,
    alg: 'EdDSA',
    payloadBase64Url,
    signatureBase64Url,
    payload,
  };
}

export function verifyEntitlementLease(
  payloadBase64Url: string,
  signatureBase64Url: string,
): EntitlementLeasePayload {
  const { publicKey } = getLeaseEd25519Keys();
  const ok = crypto.verify(
    null,
    Buffer.from(`APEX-LEASE-V1.${payloadBase64Url}`, 'utf8'),
    publicKey,
    Buffer.from(signatureBase64Url, 'base64url'),
  );
  if (!ok) {
    throw new AppError(401, 'INVALID_ENTITLEMENT_LEASE', 'Entitlement lease signature invalid.');
  }
  return JSON.parse(
    Buffer.from(payloadBase64Url, 'base64url').toString('utf8'),
  ) as EntitlementLeasePayload;
}

export function parseAndFingerprintEd25519PublicKeyPem(rawPem: string): {
  normalizedPem: string;
  fingerprintSha256: string;
  keyObject: crypto.KeyObject;
} {
  let keyObj: crypto.KeyObject;
  try {
    keyObj = crypto.createPublicKey(rawPem.trim());
  } catch {
    throw new AppError(400, 'INVALID_DEVICE_PUBLIC_KEY', 'Malformed device Ed25519 public key PEM.');
  }
  if (keyObj.asymmetricKeyType !== 'ed25519') {
    throw new AppError(
      400,
      'UNSUPPORTED_DEVICE_KEY_TYPE',
      'Device public key must be an Ed25519 key.',
    );
  }
  const spkiDer = keyObj.export({ type: 'spki', format: 'der' });
  const normalizedPem = keyObj.export({ type: 'spki', format: 'pem' }).toString().trim();
  return {
    normalizedPem,
    fingerprintSha256: sha256Hex(spkiDer),
    keyObject: keyObj,
  };
}

export function verifyEd25519DeviceSignature(params: {
  publicKeyPem: string;
  canonicalMessage: string;
  signatureBase64: string;
}): boolean {
  try {
    const keyObj = crypto.createPublicKey(params.publicKeyPem);
    if (keyObj.asymmetricKeyType !== 'ed25519') {
      return false;
    }
    const normalizedSig = params.signatureBase64.trim();
    const sigBuf =
      normalizedSig.includes('-') || normalizedSig.includes('_')
        ? Buffer.from(normalizedSig, 'base64url')
        : Buffer.from(normalizedSig, 'base64');
    if (sigBuf.length !== 64) {
      return false;
    }
    return crypto.verify(null, Buffer.from(params.canonicalMessage, 'utf8'), keyObj, sigBuf);
  } catch {
    return false;
  }
}

// ----------------------------------------------------------------------------
// AES-256-GCM TOTP Secret Envelope Encryption ([12B IV][16B TAG][CIPHERTEXT])
// ----------------------------------------------------------------------------

let cachedTotpAesKey: Buffer | null = null;

function getTotpAes256Key(): Buffer {
  if (cachedTotpAesKey) return cachedTotpAesKey;
  loadBackendEnv();
  const hex = process.env.TOTP_AES256_KEY_HEX;
  if (!hex || !/^[0-9a-fA-F]{64}$/.test(hex)) {
    if (process.env.NODE_ENV === 'production') {
      throw new Error('FATAL: TOTP_AES256_KEY_HEX (64 hex chars = 32 bytes) is required in production');
    }
    cachedTotpAesKey = crypto.createHash('sha256').update('dev-only-totp-aes-key').digest();
    return cachedTotpAesKey;
  }
  cachedTotpAesKey = Buffer.from(hex, 'hex');
  return cachedTotpAesKey;
}

export function encryptTotpSecret(secretBase32: string, userIdAad: string): Buffer {
  const key = getTotpAes256Key();
  const iv = crypto.randomBytes(12);
  const cipher = crypto.createCipheriv('aes-256-gcm', key, iv);
  cipher.setAAD(Buffer.from(`totp:${userIdAad}`, 'utf8'));
  const encrypted = Buffer.concat([cipher.update(secretBase32, 'utf8'), cipher.final()]);
  const tag = cipher.getAuthTag();
  return Buffer.concat([iv, tag, encrypted]);
}

export function decryptTotpSecret(packed: Buffer, userIdAad: string): string {
  if (packed.length <= 28) {
    throw new AppError(500, 'TOTP_DECRYPT_ERROR', 'Corrupted MFA secret envelope.');
  }
  const key = getTotpAes256Key();
  const iv = packed.subarray(0, 12);
  const tag = packed.subarray(12, 28);
  const ciphertext = packed.subarray(28);
  const decipher = crypto.createDecipheriv('aes-256-gcm', key, iv);
  decipher.setAAD(Buffer.from(`totp:${userIdAad}`, 'utf8'));
  decipher.setAuthTag(tag);
  const plain = Buffer.concat([decipher.update(ciphertext), decipher.final()]);
  return plain.toString('utf8');
}

// ----------------------------------------------------------------------------
// RFC 6238 TOTP (Base32 + HMAC-SHA1 6-digit 30s step)
// ----------------------------------------------------------------------------

const BASE32_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';

export function encodeBase32(buf: Buffer): string {
  let bits = 0;
  let value = 0;
  let output = '';
  for (const byte of buf) {
    value = (value << 8) | byte;
    bits += 8;
    while (bits >= 5) {
      output += BASE32_ALPHABET[(value >>> (bits - 5)) & 31];
      bits -= 5;
    }
  }
  if (bits > 0) {
    output += BASE32_ALPHABET[(value << (5 - bits)) & 31];
  }
  return output;
}

export function decodeBase32(base32: string): Buffer {
  const cleaned = base32.toUpperCase().replace(/=+$/, '').replace(/\s+/g, '');
  let bits = 0;
  let value = 0;
  const out: number[] = [];
  for (const ch of cleaned) {
    const idx = BASE32_ALPHABET.indexOf(ch);
    if (idx === -1) {
      throw new AppError(400, 'INVALID_BASE32', 'Invalid Base32 TOTP secret.');
    }
    value = (value << 5) | idx;
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return Buffer.from(out);
}

export function generateTotpSecretBase32(): string {
  return encodeBase32(crypto.randomBytes(20));
}

export function buildOtpAuthUri(email: string, secretBase32: string, issuer = 'APEX SNIPER VIP'): string {
  const label = encodeURIComponent(`${issuer}:${email}`);
  const iss = encodeURIComponent(issuer);
  return `otpauth://totp/${label}?secret=${secretBase32}&issuer=${iss}&algorithm=SHA1&digits=6&period=30`;
}

export function computeTotpCode(secretBase32: string, unixTimeMs = Date.now(), stepOffset = 0): string {
  const key = decodeBase32(secretBase32);
  const counter = BigInt(Math.floor(unixTimeMs / 1000 / 30) + stepOffset);
  const counterBuf = Buffer.alloc(8);
  counterBuf.writeBigUInt64BE(counter);

  const hmac = crypto.createHmac('sha1', key).update(counterBuf).digest();
  const offset = (hmac[hmac.length - 1] ?? 0) & 0x0f;
  const binary =
    (((hmac[offset] ?? 0) & 0x7f) << 24) |
    (((hmac[offset + 1] ?? 0) & 0xff) << 16) |
    (((hmac[offset + 2] ?? 0) & 0xff) << 8) |
    ((hmac[offset + 3] ?? 0) & 0xff);
  return String(binary % 1_000_000).padStart(6, '0');
}

export function verifyTotpCode(secretBase32: string, candidateCode: string, unixTimeMs = Date.now()): boolean {
  const normalized = candidateCode.trim();
  if (!/^\d{6}$/.test(normalized)) {
    return false;
  }
  for (const offset of [-1, 0, 1]) {
    if (constantTimeEqualStr(computeTotpCode(secretBase32, unixTimeMs, offset), normalized)) {
      return true;
    }
  }
  return false;
}
