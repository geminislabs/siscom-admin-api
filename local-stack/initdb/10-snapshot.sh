#!/usr/bin/env bash
# initdb del stack de Teams: carga el snapshot del esquema productivo
# (tests/schema, montado en /schema). Corre solo con el volumen vacío.
#
# Mismo procedimiento que tests/esquema_desechable.py: el export no ordena por
# dependencias, así que se carga en dos pasadas. La primera es silenciosa; la
# segunda informa de lo que sobreviva salvo el ruido conocido. Después,
# local-stack/migrate.sh estampa 025 y corre `alembic upgrade head`.
set -euo pipefail

cargar() {
  psql -q -X -v ON_ERROR_STOP=0 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$1" 2>&1 \
    | grep -E '^psql:.*ERROR' || true
}

shopt -s nullglob
fragmentos=(/schema/*.sql)
[ ${#fragmentos[@]} -gt 0 ] || { echo "initdb: no hay snapshot en /schema" >&2; exit 1; }

echo "initdb: snapshot, primera pasada"
for f in "${fragmentos[@]}"; do cargar "$f" >/dev/null; done

echo "initdb: snapshot, segunda pasada"
reales=0
for f in "${fragmentos[@]}"; do
  errores=$(cargar "$f" | grep -v -e 'already exists' -e '_timescaledb_functions' || true)
  if [ -n "$errores" ]; then
    reales=$((reales + $(printf '%s\n' "$errores" | wc -l)))
    echo "  $(basename "$f"): $(printf '%s\n' "$errores" | head -3)"
  else
    echo "  $(basename "$f"): ok"
  fi
done
echo "initdb: $reales errores no benignos"
