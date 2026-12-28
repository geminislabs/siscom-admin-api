# NEXUS-S3-BLK-01 · T10: validación final

- Rama: `story/nexus-s3-blk-01-admin-api-los` (base `sprint-4` @ `85cb54e`)
- Punta evaluada: `2faaf79` (el commit de este informe solo agrega este archivo)
- Decisión que se implementa: DEC-5EEBDF
- Fecha: 2026-12-26. Todo se corrió en local, sin producción ni VPN.

## 1. Verificación (`make validate`)

| Paso | Comando | Resultado |
| ---- | ------- | --------- |
| Lint | `ruff check app/ tests/` | `All checks passed!` |
| Formato | `.venv/bin/black --check app/ tests/` | `414 files would be left unchanged.` |
| Suite con cobertura, PostgreSQL 17.12 de Homebrew | ver §1.1 | `2284 passed, 6 skipped, 199 warnings in 279.28s (0:04:39)`, exit 0 |
| Cobertura | la misma corrida | `Required test coverage of 65.0% reached. Total coverage: 82.63%` |
| Suite con el comando del orquestador (`localhost:55432`) | `.venv/bin/python -m pytest tests/ -q -p no:cacheprovider` | `2284 passed, 6 skipped, 199 warnings in 312.04s (0:05:12)`, exit 0 (cobertura 82.64 %) |
| Tests de la historia | ver §3, paso 1 | `114 passed` |
| Imagen | `docker build` con un tag propio, borrada al terminar | exit 0 |

La suite pasó de 2215 tests (BLK-02) a 2284. Los 6 `skipped` no tienen que ver
con esta historia: 3 están en `tests/test_orders.py` y 3 necesitan `shellcheck`,
que no está instalado en esta máquina.

### 1.1 El Postgres de Homebrew en `:5432` sigue roto

Igual que en BLK-02, el servicio que escucha en `:5432` corre la versión 17.7,
pero Homebrew ya instaló los archivos 17.12 en disco. Por eso, el primer bloque
`DO $$` falla:

```text
could not load library "/opt/homebrew/lib/postgresql@17/plpgsql.dylib":
Symbol not found: _DatumGetHeapTupleHeader
```

No lo reinicié porque guarda otras bases. En su lugar usé un clúster temporal con
los mismos binarios 17.12 de Homebrew. La corrida es el comando de C1:

```bash
B=/opt/homebrew/Cellar/postgresql@17/17.12/bin; D=$(mktemp -d /tmp/pg.XXXX)
$B/initdb -D $D/data -U "$USER" -A trust -E UTF8 --locale=C
$B/pg_ctl -D $D/data -l $D/log -w start \
  -o "-p 55499 -c listen_addresses=localhost -c unix_socket_directories=$D"
PGTZ=UTC OTEL_SDK_DISABLED=true TEST_DB_PORT=55499 TEST_DB_USER="$USER" TEST_DB_PASSWORD="" \
  .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term
$B/pg_ctl -D $D/data stop
```

## 2. Nota de migración

Esta historia **no trae migración nueva**: el diff contra `sprint-4` no toca
`app/db/migrations/`.

`python scripts/nota-de-migracion.py sprint-4 --md`:

> **Migraciones**
>
> Ninguna. La cabeza sigue en `051_data_token_scope_refs`.
>
> **Rollback**: redesplegar el tag anterior. No toca el esquema.

Contra el último tag (`python scripts/nota-de-migracion.py v1.69.0 --md`) salen
`048`, `049`, `050` y `051`. Esas cuatro son de todo el sprint 4, no de esta
historia. La nota completa va en el PR de `sprint-4` al tronco. La cabeza queda
igual: `051_data_token_scope_refs`.

## 3. Cómo probarlo

1. Tests de la historia, junto con el alcance del data token. Deben dar `114 passed`:

   ```bash
   .venv/bin/python -m pytest tests/test_team_share_out_schema.py tests/test_team_share_refs.py \
     tests/test_team_share_refs_reasignacion_marca.py tests/test_team_share_refs_sin_derecho.py \
     tests/test_team_shares_openapi.py tests/test_shared_units_scope.py \
     -q -p no:cacheprovider --no-cov
   ```

2. En el stack local, el usuario B (receptor de un share de vehículo de A) llama
   `GET /api/v1/teams/{team_id}/shares`. El share vigente trae `unit_ref`,
   `device_ref`, `unit_name` y `plate`. Después, A pausa el share con `PATCH` y la
   siguiente respuesta trae los cuatro campos en `null`.
3. El `unit_ref` y el `device_ref` del paso 2 coinciden con las referencias que
   concede `POST /auth/data-token` a B en ese momento. El cuerpo nunca contiene el
   IMEI, `organization_id` ni `account_id`.
