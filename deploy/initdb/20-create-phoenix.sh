#!/usr/bin/env bash
# Fresh-volume path only. Existing volumes use bootstrap provision-tracing-db.
# No set -x: never print the generated credential.
set -eu
if [ -n "${PHOENIX_DB_PASSWORD:-}" ]; then
psql --no-psqlrc --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 --set=phoenix_password="$PHOENIX_DB_PASSWORD" <<'SQL'
CREATE ROLE phoenix LOGIN PASSWORD :'phoenix_password'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE DATABASE phoenix OWNER phoenix;
REVOKE ALL ON DATABASE phoenix FROM PUBLIC;
GRANT CONNECT ON DATABASE phoenix TO phoenix;
SQL
psql --no-psqlrc --username "$POSTGRES_USER" --dbname phoenix \
  --set=ON_ERROR_STOP=1 <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO phoenix;
GRANT USAGE, CREATE ON SCHEMA public TO phoenix;
SQL
fi
