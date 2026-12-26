#!/bin/sh
set -eu

PGPASSWORD="$(cat /run/secrets/postgres_password)"
: "${PGPASSWORD:?PostgreSQL password is empty}"
export PGPASSWORD
exec "$@"
