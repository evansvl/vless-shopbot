#!/usr/bin/env bash
set -Eeuo pipefail
# This runs on every deployment, including after a partially completed first install.
[[ "$SHOPBOT_DB_USER" =~ ^[a-zA-Z_][a-zA-Z0-9_]{0,62}$ && "$SHOPBOT_DB_USER" != postgres ]] || { echo 'Invalid application database role.' >&2; exit 1; }
[[ "$SHOPBOT_DB_NAME" =~ ^[a-zA-Z_][a-zA-Z0-9_]{0,62}$ && "$SHOPBOT_DB_NAME" != postgres ]] || { echo 'Invalid application database name.' >&2; exit 1; }
export PGPASSWORD="$POSTGRES_PASSWORD"
for ((attempt=0; attempt<60; attempt++)); do
    if pg_isready --host "$PGHOST" --username "$POSTGRES_USER" --dbname postgres >/dev/null 2>&1; then break; fi
    sleep 1
done
# psql variables quote identifiers/literals. Terse errors never echo password-bearing SQL.
psql --no-psqlrc --host "$PGHOST" --set ON_ERROR_STOP=1 --set ECHO=none \
    --set VERBOSITY=terse --username "$POSTGRES_USER" --dbname postgres \
    --set app_user="$SHOPBOT_DB_USER" --set app_db="$SHOPBOT_DB_NAME" \
    --set app_password="$SHOPBOT_DB_PASSWORD" <<'SQL'
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET statement_timeout = '60s';
-- A session lock also covers CREATE DATABASE, which cannot run in a transaction.
SELECT pg_advisory_lock(826301090125);
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'app_user', :'app_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'app_db', :'app_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'app_db') \gexec
SQL
role_safe=$(psql --no-psqlrc --host "$PGHOST" --set ON_ERROR_STOP=1 --tuples-only --no-align \
    --username "$POSTGRES_USER" --dbname postgres \
    --set app_user="$SHOPBOT_DB_USER" --set app_db="$SHOPBOT_DB_NAME" <<'SQL'
SELECT NOT r.rolsuper AND NOT r.rolcreatedb AND NOT r.rolcreaterole
       AND NOT r.rolreplication AND NOT r.rolbypassrls AND r.rolcanlogin
       AND EXISTS(SELECT 1 FROM pg_database WHERE datname=:'app_db' AND datdba=r.oid)
FROM pg_roles AS r WHERE r.rolname=:'app_user';
SQL
)
[[ "$role_safe" == t ]] || { echo 'Application database ownership/role requires review; nothing was reset.' >&2; exit 1; }
# Existing credentials are verified, never silently replaced.
PGPASSWORD="$SHOPBOT_DB_PASSWORD" psql --no-psqlrc --host "$PGHOST" \
    --username "$SHOPBOT_DB_USER" --dbname "$SHOPBOT_DB_NAME" --command 'SELECT 1' >/dev/null
