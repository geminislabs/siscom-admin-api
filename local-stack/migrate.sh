#!/bin/sh
# Lleva la base del stack de Teams a `head`. Idempotente.
#
# Con la base recién creada por initdb no hay alembic_version: el snapshot
# corresponde a 025_device_and_unit_refs (tests/schema/README.md), así que se
# estampa esa revisión antes de subir. En arranques posteriores solo sube.
set -eu

export PGPASSWORD="$DB_PASSWORD"
hay_version=$(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -tAX \
  -c "SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename='alembic_version'")

if [ "$hay_version" = "0" ]; then
  echo "migrate: base nueva, alembic stamp ${SNAPSHOT_REVISION:-025_device_and_unit_refs}"
  python -m alembic stamp "${SNAPSHOT_REVISION:-025_device_and_unit_refs}"
fi

echo "migrate: alembic upgrade head"
python -m alembic upgrade head
python -m alembic current
