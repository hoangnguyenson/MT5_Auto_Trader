#!/bin/sh
set -eu

psql -v ON_ERROR_STOP=1 \
  -v migrator_pw="$APP_MIGRATOR_PASSWORD" \
  -v login_pw="$APP_LOGIN_PASSWORD" \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" <<-'EOSQL'
  SELECT
    pg_catalog.set_config('init.migrator_pw', :'migrator_pw', false),
    pg_catalog.set_config('init.login_pw', :'login_pw', false);

  DO $$
  BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_migrator') THEN
      EXECUTE format(
        'CREATE ROLE app_migrator LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
        pg_catalog.current_setting('init.migrator_pw')
      );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_rw') THEN
      CREATE ROLE app_rw NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_login') THEN
      EXECUTE format(
        'CREATE ROLE app_login LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
        pg_catalog.current_setting('init.login_pw')
      );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_audit_definer') THEN
      CREATE ROLE app_audit_definer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT BYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_lookup_definer') THEN
      CREATE ROLE app_lookup_definer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT BYPASSRLS;
    END IF;
  END
  $$;

  GRANT app_rw TO app_login;
  GRANT app_audit_definer TO app_migrator;
  GRANT app_lookup_definer TO app_migrator;
  CREATE EXTENSION IF NOT EXISTS pgcrypto;
  REVOKE ALL ON SCHEMA public FROM PUBLIC;
  GRANT ALL ON SCHEMA public TO app_migrator;
  GRANT USAGE ON SCHEMA public TO app_rw, app_audit_definer, app_lookup_definer;
EOSQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -c "ALTER DATABASE \"${POSTGRES_DB}\" OWNER TO app_migrator; ALTER SCHEMA public OWNER TO app_migrator;"
