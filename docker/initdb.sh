#!/bin/sh
# Runs once, when the Postgres volume is first created. Creates the plain app role and its
# database. The app must not connect as a superuser: row-level security does not apply to
# superusers or BYPASSRLS roles, and recap refuses to start as one.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_password="$APP_DB_PASSWORD" <<'SQL'
CREATE ROLE recap LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
CREATE DATABASE recap OWNER recap;
SQL
