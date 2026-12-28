#!/usr/bin/env bash
# Permesi quickstart PostgreSQL bootstrap (development only).
# Passes the mounted owner credentials to the canonical include tree (00_init.sql),
# then runs the development-only Genesis seed and an owner-authenticated
# verify_permesi.sql. Records the pre-bootstrap database count for the OpenBao
# retained-database guard.
set +x
set -euo pipefail
unset PGPASSWORD

PG_HOST="${PG_HOST:?PG_HOST required}"
PG_PORT="${PG_PORT:-5432}"
CRED_DIR="${CRED_DIR:-/credentials}"
STATE_DIR="${STATE_DIR:-/state}"

# Preserve trailing bytes while reading, then reject line breaks unsupported by
# libpq's line-oriented password file. Never include credential bytes in errors.
read_password() {
  local value
  value="$(cat "${CRED_DIR}/$1" && printf '.')" || return
  value="${value%.}"
  case "$value" in
    *$'\n'*|*$'\r'*) echo "sql-bootstrap: credential $1 contains unsupported line breaks" >&2; exit 1 ;;
  esac
  printf '%s' "$value"
}
ADMIN_PW="$(read_password postgres-admin-password)"
PERMESI_DB_OWNER_PASSWORD="$(read_password openbao-permesi-password)"
GENESIS_DB_OWNER_PASSWORD="$(read_password openbao-genesis-password)"

# Bounded wait for PostgreSQL.
for _ in $(seq 1 90); do
  pg_isready -q -h "${PG_HOST}" -p "${PG_PORT}" && break
  sleep 2
done
pg_isready -h "${PG_HOST}" -p "${PG_PORT}"

# Restrictive .pgpass in this container's private memory volume: administrator
# and both owners. No PGPASSWORD, so `\connect` authenticates as each owner.
umask 077
PGPASSFILE="$(mktemp)"
export PGPASSFILE
trap 'rm -f "${PGPASSFILE}"' EXIT
pgpass_escape() {
  local value="${1//\\/\\\\}"
  printf '%s' "${value//:/\\:}"
}
{
  printf '%s:%s:*:postgres:%s\n' "$PG_HOST" "$PG_PORT" "$(pgpass_escape "$ADMIN_PW")"
  printf '%s:%s:genesis:%s:%s\n' "$PG_HOST" "$PG_PORT" "openbao_genesis" "$(pgpass_escape "$GENESIS_DB_OWNER_PASSWORD")"
  printf '%s:%s:permesi:%s:%s\n' "$PG_HOST" "$PG_PORT" "openbao_permesi" "$(pgpass_escape "$PERMESI_DB_OWNER_PASSWORD")"
} > "$PGPASSFILE"

admin_psql() { psql -X -h "${PG_HOST}" -p "${PG_PORT}" -U postgres -v ON_ERROR_STOP=1 "$@"; }

# Conservatively couple ALL retained application databases to their OpenBao
# identity, even before any user exists. Partial bootstrap requires explicit
# dev reset if it created databases but never persisted the OpenBao seed.
retained="$(admin_psql -d postgres -tA -c "SELECT count(*) FROM pg_database WHERE datname IN ('permesi','genesis')")"
printf '%s\n' "$retained" > "${STATE_DIR}/retained-database-count"
chmod 0644 "${STATE_DIR}/retained-database-count"

# Canonical bootstrap validates both passwords before creating either owner and
# connects as each owner through the passfile. Credentials never enter psql argv.
cd /db/sql
(export PERMESI_DB_OWNER_PASSWORD GENESIS_DB_OWNER_PASSWORD; admin_psql -d postgres -f 00_init.sql)
echo "sql-bootstrap: 00_init.sql complete"

# Credential managers have no schema ownership or inherited runtime access.
# Bootstrap with the corresponding owner password once; OpenBao immediately
# rotates it and owns the steady-state credential. Never reset existing roles.
admin_psql -d postgres -q <<'SQL'
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL password_encryption = 'scram-sha-256';
SET LOCAL log_min_messages = 'panic';
SET LOCAL log_min_error_statement = 'panic';
DO $$
DECLARE
    service text;
    verifier text;
BEGIN
    FOREACH service IN ARRAY ARRAY['permesi','genesis'] LOOP
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'openbao_' || service || '_manager') THEN
            SELECT rolpassword INTO STRICT verifier FROM pg_authid WHERE rolname = 'openbao_' || service;
            IF verifier IS NULL OR verifier NOT LIKE 'SCRAM-SHA-256$%' THEN
                RAISE EXCEPTION 'Expected a SCRAM owner verifier';
            END IF;
            -- The two roles initially accept the same mounted credential. Only the
            -- manager rotates. Keep its startup verifier inside the database.
            EXECUTE format('CREATE ROLE %I WITH LOGIN PASSWORD %L CREATEROLE',
                           'openbao_' || service || '_manager', verifier);
        END IF;
    END LOOP;
EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION USING ERRCODE = SQLSTATE, MESSAGE = 'Database credential manager creation failed';
END $$;
GRANT permesi_runtime TO openbao_permesi_manager WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
GRANT genesis_runtime TO openbao_genesis_manager WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
GRANT CONNECT ON DATABASE permesi TO openbao_permesi_manager;
GRANT CONNECT ON DATABASE genesis TO openbao_genesis_manager;
-- Revoking a lease ends the sessions of its login. A manager may do that for the logins it creates,
-- because it inherits their rights. pg_signal_backend would allow it for the whole server.
REVOKE pg_signal_backend FROM openbao_permesi_manager, openbao_genesis_manager;
ALTER ROLE openbao_permesi_manager SET createrole_self_grant = 'inherit';
ALTER ROLE openbao_genesis_manager SET createrole_self_grant = 'inherit';
-- The Genesis connection manages credentials from the maintenance database.
GRANT CONNECT ON DATABASE postgres TO openbao_genesis_manager;
COMMIT;
SQL

# Only the opt-in quickstart enables the application's explicit development seed.
# Its ON CONFLICT leaves an existing id alone. Require the exact expected row.
psql -Xw -h "${PG_HOST}" -p "${PG_PORT}" -U openbao_genesis -d genesis -v ON_ERROR_STOP=1 \
  --single-transaction -f seed_test_client.sql -f - <<'SQL'
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM public.clients WHERE id = 0 AND name = '__test_only__'
        AND uuid = '00000000-0000-0000-0000-000000000000' AND NOT is_reserved) THEN
        RAISE EXCEPTION 'Genesis quickstart client does not match the development seed';
    END IF;
END $$;
SQL

# Explicit owner-authenticated verification (transactional, rolls back).
psql -X -h "${PG_HOST}" -p "${PG_PORT}" -U openbao_permesi -d permesi -v ON_ERROR_STOP=1 -f verify_permesi.sql
echo "sql-bootstrap: verify_permesi.sql (as openbao_permesi) complete"

echo "sql-bootstrap: complete"
