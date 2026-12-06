#!/usr/bin/env bash
# Executed by the official PostgreSQL entrypoint only on an empty data volume.
# No set -x: credentials must not be echoed to container logs.
set -eu

psql --no-psqlrc --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=ON_ERROR_STOP=1 \
  --set=litellm_user="$LITELLM_DB_USER" \
  --set=litellm_password="$LITELLM_DB_PASSWORD" \
  --set=litellm_db="$LITELLM_DB_NAME" \
  --set=assistant_user="$ASSISTANT_DB_USER" \
  --set=assistant_password="$ASSISTANT_DB_PASSWORD" \
  --set=assistant_db="$ASSISTANT_DB_NAME" <<'SQL'
CREATE ROLE :"litellm_user" LOGIN PASSWORD :'litellm_password'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE :"assistant_user" LOGIN PASSWORD :'assistant_password'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE DATABASE :"litellm_db" OWNER :"litellm_user";
CREATE DATABASE :"assistant_db" OWNER :"assistant_user";
REVOKE ALL ON DATABASE :"litellm_db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"assistant_db" FROM PUBLIC;
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
GRANT CONNECT ON DATABASE :"litellm_db" TO :"litellm_user";
GRANT CONNECT ON DATABASE :"assistant_db" TO :"assistant_user";
SQL

psql --no-psqlrc --username "$POSTGRES_USER" --dbname "$ASSISTANT_DB_NAME" \
  --set=ON_ERROR_STOP=1 --set=assistant_user="$ASSISTANT_DB_USER" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO :"assistant_user";
GRANT USAGE, CREATE ON SCHEMA public TO :"assistant_user";
SQL

psql --no-psqlrc --username "$POSTGRES_USER" --dbname "$LITELLM_DB_NAME" \
  --set=ON_ERROR_STOP=1 --set=litellm_user="$LITELLM_DB_USER" <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO :"litellm_user";
GRANT USAGE, CREATE ON SCHEMA public TO :"litellm_user";
SQL
