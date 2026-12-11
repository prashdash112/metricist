#!/bin/sh
# Runs once, when the container starts with an empty data volume.
set -eu

psql -v ON_ERROR_STOP=1 \
    -v anchor="${DEMO_ANCHOR:-}" \
    -v ro_password="$DEMO_RO_PASSWORD" \
    --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -f /demo/schema.sql -f /demo/seed.sql -f /demo/roles.sql
