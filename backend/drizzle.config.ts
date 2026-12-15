import { defineConfig } from 'drizzle-kit';

export default defineConfig({
  dialect: 'postgresql',
  schema: './src/db/schema/index.ts',
  out: './src/db/migrations',
  dbCredentials: {
    url: process.env.MIGRATION_DATABASE_URL || 'postgresql://app_migrator:local_migrator_dev_only@127.0.0.1:55432/mt5_saas',
  },
});
