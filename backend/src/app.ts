import cookieParser from 'cookie-parser';
import cors from 'cors';
import express, { type Express, type Request } from 'express';
import helmet from 'helmet';
import pg from 'pg';
import { globalErrorHandler, notFoundHandler, AppError } from './common/errors.ts';
import { rateLimitMiddleware } from './common/rate_limit.ts';
import { loadBackendEnv } from './config/env.ts';
import { withLookupBootstrapContext } from './db/client.ts';
import { requestContextMiddleware } from './middleware/request_context.ts';
import { buildOpenApi31Spec } from './openapi/spec.ts';
import { createAdminDashboardRouter } from './modules/admin/admin.routes.ts';
import { AdminService } from './modules/admin/admin.service.ts';
import { createAgentGatewayRouter } from './modules/agent_gateway/agent_gateway.routes.ts';
import { AgentGatewayService } from './modules/agent_gateway/agent_gateway.service.ts';
import { createAuthRouter } from './modules/auth/auth.routes.ts';
import type { GoogleCodeExchangeVerifier } from './modules/auth/auth.service.ts';
import {
  createAdminBillingRouter,
  createAffiliateRouter,
  createPaymentsRouter,
  createPlansRouter,
  createSubscriptionsRouter,
} from './modules/billing/billing.routes.ts';
import { BillingService } from './modules/billing/billing.service.ts';
import {
  createAdminLicensingRouter,
  createLicensingRouter,
} from './modules/licensing/licensing.routes.ts';
import { LicensingService } from './modules/licensing/licensing.service.ts';
import { createMt5Router } from './modules/mt5/mt5.routes.ts';
import { Mt5AccountService } from './modules/mt5/mt5.service.ts';
import { createRbacAdminRouter } from './modules/rbac/rbac.routes.ts';
import { createReleasesRouter } from './modules/releases/releases.routes.ts';
import {
  createAdminTradingRouter,
  createTradingRouter,
} from './modules/trading/trading.routes.ts';
import { TradingJobService } from './modules/trading/trading.service.ts';
import { createUsersRouter } from './modules/users/users.routes.ts';
import {
  createAdminCommodityRouter,
  createCommodityRouter,
} from './modules/commodity/commodity.routes.ts';
import { CommodityService } from './modules/commodity/commodity.service.ts';
import { createCommodityAgentGatewayRouter } from './modules/commodity_agent_gateway/commodity_agent_gateway.routes.ts';
import { CommodityAgentGatewayService } from './modules/commodity_agent_gateway/commodity_agent_gateway.service.ts';

export interface AppDependencies {
  pool: pg.Pool;
  frontendOrigins?: string[];
  googleVerifier?: GoogleCodeExchangeVerifier;
  trustProxy?: boolean | number | string;
  enableCommodityDomain?: boolean;
}

function parseTrustProxyEnv(raw: string | undefined): boolean | number | string {
  if (!raw || !raw.trim()) {
    return process.env.RAILWAY_ENVIRONMENT ? 1 : false;
  }
  const trimmed = raw.trim().toLowerCase();
  if (trimmed === 'false' || trimmed === '0') return false;
  if (trimmed === 'true') return 1;
  const numeric = Number.parseInt(trimmed, 10);
  return Number.isNaN(numeric) ? raw.trim() : numeric;
}

export function createApp(deps: AppDependencies): Express {
  loadBackendEnv();
  const app = express();
  app.disable('x-powered-by');
  app.set('trust proxy', deps.trustProxy ?? parseTrustProxyEnv(process.env.TRUST_PROXY));

  const rawOrigins =
    deps.frontendOrigins ??
    (process.env.FRONTEND_ORIGINS ?? 'http://localhost:5173,http://127.0.0.1:5173')
      .split(',')
      .map((o) => o.trim())
      .filter(Boolean);
  const allowedOrigins = new Set(rawOrigins);

  app.use(requestContextMiddleware);
  app.use(
    helmet({
      contentSecurityPolicy: {
        useDefaults: true,
        directives: {
          'default-src': ["'none'"],
          'frame-ancestors': ["'none'"],
        },
      },
      crossOriginResourcePolicy: { policy: 'same-site' },
    }),
  );

  app.use(
    cors({
      origin(origin, callback) {
        if (!origin || allowedOrigins.has(origin)) {
          callback(null, true);
          return;
        }
        callback(new AppError(403, 'CORS_ORIGIN_DENIED', 'Origin is not permitted by CORS policy.'));
      },
      credentials: true,
      methods: ['GET', 'POST', 'PATCH', 'PUT', 'DELETE', 'OPTIONS'],
      allowedHeaders: [
        'Content-Type',
        'Authorization',
        'X-CSRF-Token',
        'X-Request-Id',
        'X-Client-Platform',
        'X-Device-Id',
        'X-Timestamp',
        'X-Nonce',
        'X-Signature-Ed25519',
        'X-Agent-Version',
        'X-Hwid-Signal',
      ],
      exposedHeaders: ['X-Request-Id', 'X-RateLimit-Remaining', 'Retry-After'],
    }),
  );

  app.use(cookieParser());

  app.use(
    express.json({
      limit: '256kb',
      verify(req, _res, buf) {
        (req as Request).rawBody = Buffer.from(buf);
      },
    }),
  );

  app.get('/health/live', (_req, res) => {
    res.status(200).json({ ok: true, status: 'LIVE', ts: new Date().toISOString() });
  });

  app.get('/health/ready', async (_req, res, next) => {
    try {
      await withLookupBootstrapContext(deps.pool, async ({ client }) => {
        await client.query('SELECT 1');
      });
      res.status(200).json({ ok: true, status: 'READY', db: 'CONNECTED' });
    } catch (err) {
      next(err);
    }
  });

  app.get(
    '/api/v1/openapi.json',
    rateLimitMiddleware({ scope: 'openapi:spec:ip', maxRequests: 60, windowMs: 60_000 }),
    (_req, res) => {
      res.status(200).json(buildOpenApi31Spec());
    },
  );

  const billingService = new BillingService(deps.pool, { allowedOrigins });
  const licensingService = new LicensingService(deps.pool);
  const mt5Service = new Mt5AccountService(deps.pool);
  const tradingService = new TradingJobService(deps.pool);
  const agentGatewayService = new AgentGatewayService(deps.pool);
  const adminService = new AdminService(deps.pool, billingService);

  app.use(
    '/api/v1/auth',
    createAuthRouter({
      pool: deps.pool,
      allowedOrigins,
      googleVerifier: deps.googleVerifier,
    }),
  );
  app.use('/api/v1/users', createUsersRouter(deps.pool));
  app.use('/api/v1/plans', createPlansRouter(billingService));
  app.use('/api/v1/subscriptions', createSubscriptionsRouter(deps.pool, billingService));
  app.use('/api/v1/payments', createPaymentsRouter(deps.pool, billingService));
  app.use('/api/v1/affiliate', createAffiliateRouter(deps.pool, billingService));
  app.use('/api/v1/licenses', createLicensingRouter(deps.pool, licensingService));
  app.use('/api/v1/mt5', createMt5Router(deps.pool, mt5Service));
  app.use('/api/v1/trading', createTradingRouter(deps.pool, tradingService));
  app.use('/api/v1/agent', createAgentGatewayRouter(deps.pool, agentGatewayService));
  app.use('/api/v1/releases', createReleasesRouter(deps.pool));
  app.use('/api/v1/bot', createReleasesRouter(deps.pool));
  app.use('/api/v1/admin', createRbacAdminRouter(deps.pool));
  app.use('/api/v1/admin', createAdminBillingRouter(deps.pool, billingService));
  app.use('/api/v1/admin', createAdminLicensingRouter(deps.pool, licensingService));
  app.use('/api/v1/admin', createAdminTradingRouter(deps.pool, tradingService));
  app.use('/api/v1/admin', createAdminDashboardRouter(deps.pool, adminService));

  const commodityEnabled =
    deps.enableCommodityDomain ??
    String(process.env.COMMODITY_DOMAIN_ENABLED ?? '').toLowerCase() === 'true';

  if (commodityEnabled) {
    const commodityService = new CommodityService(deps.pool);
    const commodityAgentGatewayService = new CommodityAgentGatewayService(deps.pool);
    app.use('/api/v1/commodity', createCommodityRouter(deps.pool, commodityService));
    app.use(
      '/api/v1/commodity-agent',
      createCommodityAgentGatewayRouter(deps.pool, commodityAgentGatewayService),
    );
    app.use('/api/v1/admin', createAdminCommodityRouter(deps.pool, commodityService));
  }

  app.use(notFoundHandler);
  app.use(globalErrorHandler);

  return app;
}
