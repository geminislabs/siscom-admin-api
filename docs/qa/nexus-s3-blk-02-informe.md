# NEXUS-S3-BLK-02 · T10 — verificación y cuerpo del PR

- Rama: `story/nexus-s3-blk-02-admin-api-reasignar` (base `sprint-4` @ `7ed7263`)
- Punta evaluada: `d2e4341` (el commit de este informe solo agrega este archivo)
- Fecha: 2026-12-26. Todo en local: ni producción ni la VPN.

No hay PR abierto (los agentes no hacen push). El cuerpo va listo para pegar en
la sección 3.

## 1. Verificación

| Paso | Comando | Resultado |
| ---- | ------- | --------- |
| Lint | `make lint` | `All checks passed!` |
| Formato | `.venv/bin/black --check app/ tests/` | `408 files would be left unchanged.` |
| Suite, PostgreSQL 17.12 de Homebrew | ver abajo | `2215 passed, 6 skipped` en 265.52 s, exit 0 |
| Cobertura | la misma corrida | **82.56 %** (la tarea exige ≥80 %) |
| Suite, comando del orquestador (`localhost:55432`) | `.venv/bin/python -m pytest tests/ -q -p no:cacheprovider` | `2215 passed, 6 skipped` in 306.57 s, exit 0 |
| Imagen | `docker build` con tag propio, borrado después | exit 0 |
| Deriva | `scripts/verificar-deriva.py` | No aplica: T3 no añadió migración |

Los 6 `skipped` son ajenos a esta historia: 3 de `tests/test_orders.py` y 3 que
necesitan `shellcheck`, que no está instalado en esta máquina.

### El Postgres de Homebrew en `:5432` está roto

La suite **no** se corrió contra el servicio que escucha en `:5432`. Ese proceso
es 17.7, pero Homebrew ya actualizó los archivos en disco a 17.12, y al primer
bloque `DO $$` falla con:

```text
could not load library "/opt/homebrew/lib/postgresql@17/plpgsql.dylib":
Symbol not found: _DatumGetHeapTupleHeader
```

Es un problema del servicio, no del código. No se reinició porque aloja otras
bases. En su lugar se usó un clúster temporal con los binarios 17.12 de Homebrew:

```bash
B=/opt/homebrew/Cellar/postgresql@17/17.12/bin; D=$(mktemp -d /tmp/pg.XXXX)
$B/initdb -D $D/data -U "$USER" -A trust -E UTF8 --locale=C
$B/pg_ctl -D $D/data -l $D/log -w start \
  -o "-p 55499 -c listen_addresses=localhost -c unix_socket_directories=$D"
PGTZ=UTC OTEL_SDK_DISABLED=true TEST_DB_PORT=55499 TEST_DB_USER="$USER" TEST_DB_PASSWORD="" \
  .venv/bin/python -m pytest tests/ -q -p no:cacheprovider --cov=app --cov-report=term
$B/pg_ctl -D $D/data stop
```

Sin las variables `TEST_DB_*`, los tests usan `localhost:55432` (Docker).

## 2. Medición en el stack local (corrida de T9)

T10 no repitió la medición: revisó los logs de T9 en `local-stack/e2e-evidence/`
(ignorados por git). También comparó el hash de `app/**/*.py` de las imágenes que
quedaron en Docker con el código: la de admin-api es igual a `d2e4341` y la de
siscom-api, a su `sprint-4` (`ae17a1c`).

`./local-stack/stack.sh e2e-pause reasignar-gps`, límite 10 000 ms desde el `DELETE`:

| Corrida (UTC) | 401 en siscom-api | Cierre WS 1008 |
| ------------- | ----------------- | -------------- |
| 20:32:42 | 910 ms | 4931 ms |
| 20:32:50 | 893 ms | 4881 ms |
| 20:32:57 | 883 ms | 4927 ms |

El caso `corte` (pausar el share), a las 20:33:04, sigue pasando: 97 ms y 5069 ms.
QA había medido 23,9 s al reasignar el GPS.

## 3. Cuerpo del PR

### ¿Qué hace este PR?

Al quitarle o cambiarle el GPS a una unidad compartida en Teams, quien la veía por
el share pierde el acceso en ≤10 s. Antes no se encolaba su revocación y QA midió 23,9 s.

- `session_revocation.py`: `before_flush` detecta los `UnitDevice` que se cierran,
  cambian de unidad o se borran abiertos. Por cada viewer de un share de vehículo
  `active` inserta en `revocation_outbox` una fila con motivo `unit_device_changed`.
  Valkey se escribe después del commit, con el vaciado que ya existía.
- `access_control.py`: por `shared` solo se emiten los GPS asignados hoy. Antes, al
  renovar el token, el viewer recuperaba la referencia y el IMEI del GPS retirado.
- El share sigue `active`: si la unidad recibe otro GPS, el viewer lo ve al renovar.
- `local-stack/stack.sh`: caso nuevo `e2e-pause reasignar-gps`.

### Tipo de cambio

- [x] Bug fix
- [x] Tests

### Migraciones y rollback

Respecto a `sprint-4` (`python scripts/nota-de-migracion.py sprint-4 --md`):

> **Migraciones**
>
> Ninguna. La cabeza sigue en `051_data_token_scope_refs`.
>
> **Rollback**: redesplegar el tag anterior. No toca el esquema.

Respecto al último tag (`python scripts/nota-de-migracion.py v1.69.0 --md`) salen las
de todo el sprint, no de esta historia. Van en el PR de `sprint-4` al tronco:

> **Migraciones**
>
> - `048_team_shares_y_vigencias`
> - `050_revocation_outbox`
> - `049_membresias_terminadas`
> - `051_data_token_scope_refs`
>
> Cabeza: `047_politica_de_versiones` → `051_data_token_scope_refs`
>
> **Rollback**
>
> 1. **Casi siempre basta revertir la imagen.** Las migraciones son
>    aditivas (expand/contract), así que el código anterior convive con
>    el esquema nuevo: ignora lo que no conoce. El despliegue ya revierte
>    la imagen solo si el contenedor no levanta.
>
> 2. **Solo si hace falta revertir también el esquema** — y antes de
>    desplegar el tag viejo, porque el archivo de la migración vive en la
>    imagen nueva:
>
>    ```bash
>    docker run --rm --network siscom-network --env-file .env \
>      siscom-admin-api:latest alembic downgrade 047_politica_de_versiones
>    ```
>
>    Sin este paso, desplegar un tag anterior falla con
>    `Can't locate revision identified by '051_data_token_scope_refs'`.
>
>    ⚠️ El downgrade **borra** lo que la migración creó. Es seguro poco
>    después de liberar; deja de serlo en cuanto entre dato nuevo.

### Cómo probarlo

1. El defecto y su arreglo (T1). Las tres variantes daban `xfail` antes del arreglo:

   ```bash
   .venv/bin/python -m pytest tests/test_session_revocation_reasignar_gps.py -q -p no:cacheprovider --no-cov
   ```

2. Casos negativos, de marca y con Valkey caído (T8), con la detección y el alcance
   del token. Resultado esperado: `112 passed`.

   ```bash
   .venv/bin/python -m pytest tests/test_session_revocation_reasignar_gps.py \
     tests/test_session_revocation_gps_deteccion.py tests/test_shared_units_scope.py \
     tests/test_team_tenant_isolation.py -q -p no:cacheprovider --no-cov
   ```

3. De punta a punta en el stack local (T9), sin otra demo corriendo:

   ```bash
   scripts/review.sh up
   ./local-stack/stack.sh e2e-pause reasignar-gps
   scripts/review.sh down
   ```

   Debe terminar con `✅ e2e-pause reasignar-gps: pasa` y los dos deltas (401 y
   cierre 1008) en 10 000 ms o menos.
