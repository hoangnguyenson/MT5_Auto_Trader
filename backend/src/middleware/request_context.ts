import type { NextFunction, Request, Response } from 'express';
import type { DbTxContext } from '../db/client.ts';
import { uuidv7 } from '../db/schema/utils.ts';

export interface AuthenticatedPrincipal {
  userId: string;
  email: string;
  sessionId: string;
  roles: string[];
  permissions: Set<string>;
  mfaVerified: boolean;
  entitlementVersion: number;
}

declare global {
  namespace Express {
    interface Request {
      requestId: string;
      clientIp: string;
      clientUserAgent: string;
      rawBody?: Buffer;
      auth?: AuthenticatedPrincipal;
      withTenantDb?: <T>(fn: (ctx: DbTxContext) => Promise<T>) => Promise<T>;
    }
  }
}

export function requestContextMiddleware(req: Request, res: Response, next: NextFunction): void {
  const incomingId = req.header('x-request-id');
  const requestId =
    incomingId && /^[a-zA-Z0-9._-]{4,64}$/.test(incomingId) ? incomingId : uuidv7();

  req.requestId = requestId;
  res.setHeader('X-Request-Id', requestId);

  const rawIp = req.ip || req.socket?.remoteAddress || '127.0.0.1';
  req.clientIp = rawIp.slice(0, 64);

  const ua = req.header('user-agent') ?? 'unknown';
  req.clientUserAgent = ua.slice(0, 512);

  next();
}
