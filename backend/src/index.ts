import { createApp } from './app.ts';
import { logger } from './common/logger.ts';
import { loadBackendEnv } from './config/env.ts';
import { createAppDatabasePool } from './db/client.ts';
import {
  assertRuntimePoolLeastPrivilege,
  bootstrapDatabaseIfConfigured,
} from './db/railway_bootstrap.ts';
import { BillingService } from './modules/billing/billing.service.ts';
import { TradingJobService } from './modules/trading/trading.service.ts';

async function startServer(): Promise<void> {
  loadBackendEnv();

  // On Railway (or when AUTO_BOOTSTRAP_DB=true / BOOTSTRAP_DATABASE_URL is configured),
  // automatically bootstrap the 5 PostgreSQL roles, pgcrypto, migrations & catalog seed,
  // and switch the runtime pool strictly to the non-superuser NOBYPASSRLS `app_login` role.
  const bootstrapOutcome = await bootstrapDatabaseIfConfigured();

  const port = Number.parseInt(process.env.PORT ?? '4000', 10) || 4000;
  const pool = createAppDatabasePool(bootstrapOutcome.runtimeDatabaseUrl);

  // Hard security guard: refuse to open HTTP traffic if runtime pool is superuser or BYPASSRLS
  await assertRuntimePoolLeastPrivilege(pool);

  const app = createApp({ pool });
  const billingSweeper = new BillingService(pool);
  const tradingSweeper = new TradingJobService(pool);

  const server = app.listen(port, '0.0.0.0', () => {
    logger.info(`APEX SNIPER SaaS Backend listening on 0.0.0.0:${port}`, {
      autoBootstrappedDb: bootstrapOutcome.bootstrapped,
      railwayEnvironment: process.env.RAILWAY_ENVIRONMENT ?? null,
    });
  });

  // Background 30s sweeper for overdue subscriptions & timed-out EXECUTING -> UNKNOWN jobs
  const sweepInterval = setInterval(async () => {
    try {
      await billingSweeper.sweepExpiredSubscriptions();
      await tradingSweeper.sweepTimedOutJobs();
    } catch (err) {
      logger.error('Background maintenance sweep failed', {
        errorMessage: err instanceof Error ? err.message : String(err),
      });
    }
  }, 30_000);
  sweepInterval.unref();

  function shutdown(signal: string) {
    logger.info(`Received ${signal}, shutting down gracefully...`);
    clearInterval(sweepInterval);
    server.close(async () => {
      await pool.end();
      process.exit(0);
    });
  }

  process.on('SIGINT', () => shutdown('SIGINT'));
  process.on('SIGTERM', () => shutdown('SIGTERM'));
}

startServer().catch((err: unknown) => {
  logger.error('Fatal startup failure in APEX SNIPER SaaS Backend', {
    errorMessage: err instanceof Error ? err.message : String(err),
  });
  process.exit(1);
});
