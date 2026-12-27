# NEXUS-S3-10 · T4: validación del repo

- Rama: `story/nexus-s3-10-aviso-de-privacidad` (base `sprint-4` @ `926e2e7`)
- Punta evaluada: `3b5727f`. El commit de este informe solo agrega este archivo.
- Alcance de la historia en este repo: trazabilidad del aviso de privacidad de
  Teams (`docs/legal/teams-aviso-trazabilidad.md`) y un test nuevo en
  `tests/test_team_invites_visibility.py`. No cambia código de `app/`.
- Fecha: 2026-12-27. Todo se corrió en local, sin producción ni VPN.

## 1. Verificación

| Paso | Comando | Resultado |
| ---- | ------- | --------- |
| Lint | `.venv/bin/ruff check app/ tests/` | `All checks passed!` |
| Formato | `.venv/bin/black --check app/ tests/` | `414 files would be left unchanged.` |
| Suite con cobertura, PostgreSQL 17.12 de Homebrew (`siscom_test`) | ver §1.1 | `2285 passed, 6 skipped, 199 warnings in 289.92s (0:04:49)`, exit 0 |
| Cobertura | la misma corrida | `Required test coverage of 65.0% reached. Total coverage: 82.63%` |
| Suite con el comando del orquestador (`localhost:55432`) | `.venv/bin/python -m pytest tests/ -q -p no:cacheprovider` | `2285 passed, 6 skipped, 199 warnings in 314.59s (0:05:14)`, exit 0 (cobertura 82.64 %) |
| Test tocado por la historia | `.venv/bin/python -m pytest tests/test_team_invites_visibility.py -q -p no:cacheprovider --no-cov` | `31 passed` |

Se cumplen las dos referencias: ≥1569 passed (salieron 2285) y cobertura ≥80 %
(salió 82.63 %). Hay un test más que en BLK-01 (2284): el de
`887811a`, que comprueba que aceptar una invitación no comparte ningún vehículo.
Los 6 `skipped` no tienen que ver con esta historia: 3 están en
`tests/test_orders.py` y 3 necesitan `shellcheck`, que no está instalado.

### 1.1 El Postgres de Homebrew en `:5432` sigue roto

Igual que en BLK-01 y BLK-02, el proceso que escucha en `:5432` corre la
versión 17.7. En cambio, en disco solo están los binarios 17.12. Por eso,
cualquier bloque `DO $$` en `siscom_test` falla:

```text
could not load library "/opt/homebrew/lib/postgresql@17/plpgsql.dylib":
Symbol not found: _DatumGetHeapTupleHeader
```

No lo reinicié porque ese servicio guarda otras bases. Corrí la suite contra un
clúster temporal con los mismos binarios 17.12 de Homebrew y la base
`siscom_test` (la crea `tests/conftest.py`):

```bash
B=/opt/homebrew/Cellar/postgresql@17/17.12/bin; D=$(mktemp -d /tmp/pg.XXXX)
$B/initdb -D $D/data -U "$USER" -A trust -E UTF8 --locale=C
$B/pg_ctl -D $D/data -l $D/log -w start \
  -o "-p 55499 -c listen_addresses=localhost -c unix_socket_directories=$D"
PGTZ=UTC OTEL_SDK_DISABLED=true TEST_DB_PORT=55499 TEST_DB_USER="$USER" TEST_DB_PASSWORD="" \
  .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term
$B/pg_ctl -D $D/data stop
```

Nota: si se corre un test suelto mientras la suite del orquestador usa la misma
base (`:55432`), aparecen errores de fixture por contención (salieron 4 errores
en esta sesión). Corrido solo, el mismo archivo da `31 passed`. No es un fallo
del código.

## 2. Nota de migración

Esta historia **no trae migración nueva**. El diff contra `sprint-4` solo toca
`docs/legal/teams-aviso-trazabilidad.md` y `tests/test_team_invites_visibility.py`.

`.venv/bin/python scripts/nota-de-migracion.py sprint-4 --md`, exit 0:

> **Migraciones**
>
> Ninguna. La cabeza sigue en `051_data_token_scope_refs`.
>
> **Rollback**: redesplegar el tag anterior. No toca el esquema.
