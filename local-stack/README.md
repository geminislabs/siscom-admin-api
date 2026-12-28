# Stack local de Teams (NEXUS-S3-01)

Levanta en Docker todo lo que hace falta para probar Teams de punta a punta,
con datos sembrados de forma determinista:

| Servicio     | Puerto (127.0.0.1) | Imagen / origen                              |
| ------------ | ------------------ | -------------------------------------------- |
| Postgres     | `55440`            | `timescale/timescaledb:2.15.1-pg15`          |
| Valkey       | `56379`            | `valkey/valkey:8-alpine` (ACLs del data token) |
| cognito-local| `59229`            | `jagregory/cognito-local:5.3.0`              |
| admin-api    | `8090`             | este repo (`admin-api.Dockerfile`)           |
| siscom-api   | `8000`             | repo hermano `../../siscom-api`, con `DATA_TOKEN_ENFORCED=true` |

Cada puerto se puede cambiar con `TEAMS_PG_PORT`, `TEAMS_VALKEY_PORT`,
`TEAMS_COGNITO_PORT`, `TEAMS_ADMIN_API_PORT` y `TEAMS_SISCOM_API_PORT`. Si
siscom-api está en otra ruta, usa `SISCOM_API_DIR`.

## Requisitos

- Docker con Compose v2.17 o posterior (por `additional_contexts`).
- El repo `siscom-api` clonado junto a este, o bien `SISCOM_API_DIR` apuntando a él.
- `curl` y `python3` en el host. Solo los usa `stack.sh evidence`.

## Uso

```bash
./local-stack/stack.sh up        # secretos + build + initdb/alembic + siembra + health
./local-stack/stack.sh evidence  # login de A y B + última posición de la unidad de A
./local-stack/stack.sh health    # GET /health de :8090 y :8000
./local-stack/stack.sh seed      # vuelve a sembrar (idempotente)
./local-stack/stack.sh down      # apaga (conserva volúmenes)
./local-stack/stack.sh reset     # apaga y borra los volúmenes de ESTE stack
```

`up` hace lo siguiente, en este orden:

1. Genera `local-stack/.env` si no existe. Contiene claves Ed25519 del data token, PASETO y
   las contraseñas de Valkey. El archivo queda en modo `600` y git lo ignora.
2. Postgres arranca con el volumen vacío y `initdb/10-snapshot.sh` carga
   `tests/schema/*.sql`, que es el snapshot productivo (revisión
   `025_device_and_unit_refs`).
3. `migrate.sh` estampa la `025` y luego corre `alembic upgrade head`. En los
   arranques siguientes solo corre el `upgrade`.
4. `seed.py` crea los usuarios A, B, C y D en cognito-local y en la base.
5. Levanta admin-api y siscom-api y espera a que ambos `/health` respondan 200.
6. Compara `docker ps` antes y después. Falla si cambió algún contenedor que no sea `teams-local-*`.

## Aislamiento

- El proyecto compose es `siscom-teams-local`, así que `down` y `reset` solo tocan este stack.
- Los contenedores llevan el prefijo `teams-local-`.
- La red y los volúmenes son propios del stack.
- Los puertos se publican solo en `127.0.0.1`.

## Datos sembrados

Contraseña de todos: `TeamsLocal1!`. Se cambia con `TEAMS_SEED_PASSWORD`.

| Usuario | Email                 | Cuenta      | Org   | Rol    | Unidad / IMEI                |
| ------- | --------------------- | ----------- | ----- | ------ | ---------------------------- |
| A       | `a@teams.example.com` | Teams Local | Org A | owner  | Unidad A / `860000000000001` |
| B       | `b@teams.example.com` | Teams Local | Org B | owner  | Unidad B / `860000000000002` |
| C       | `c@teams.example.com` | Teams Local | Org A | member | — (sin concesiones)          |
| D       | `d@teams.example.com` | Ajena       | Org D | owner  | Unidad D / `860000000000004` |

- A y B pertenecen a la misma cuenta pero a organizaciones distintas: es el caso que resuelve un team.
- C no tiene concesiones, así que no ve unidades.
- D es de otra cuenta y sirve para probar el aislamiento (`403 TENANT_MISMATCH`).

Cada id sale de `uuid5(NS, "teams-local:<tipo>:<clave>")`, y lo mismo vale para el `sub`
de Cognito. Repetir la siembra deja la base y Cognito exactamente igual. La
última posición de cada unidad tiene fecha fija (`2026-11-16T12:00:00Z`).

## Evidencia esperada (`stack.sh evidence`)

```text
── login A (a@teams.example.com)
user=cc7db21b-8d90-5bb1-a6c1-062a77ee34e7 email=a@teams.example.com access_token=eyJ… data_token=sí
── login B (b@teams.example.com)
user=6b8fdfc2-b957-569b-9c78-d40880dc4b2b email=b@teams.example.com access_token=eyJ… data_token=sí
── siscom-api sin data token (DATA_TOKEN_ENFORCED=true → 401)
HTTP 401
── última posición de la unidad de A (device_ref=ab30fed2-0997-5769-8169-f7aa2d365461)
{"device_id":"ab30fed2-…","latitude":"19.43260000","longitude":"-99.13320000","gps_datetime":"2026-11-16T12:00:00",…}
HTTP 200
```

## e2e-pause

`stack.sh e2e-pause` es el guion E2E del corte de un share (NEXUS-S3-05c). Demuestra
contra el stack levantado, sin un Valkey falso, que si A pausa el share de su unidad
el viewer B queda cortado en 10 s o menos, aunque Valkey haya estado caído durante la
pausa. Cada paso se imprime con su marca de tiempo (ISO-8601 UTC con milisegundos).

```bash
./local-stack/stack.sh e2e-pause --help        # explica los cuatro casos (sale con 0)
./local-stack/stack.sh e2e-pause               # caso 1: corte por pausa
./local-stack/stack.sh e2e-pause extension     # caso 2: extender no corta
./local-stack/stack.sh e2e-pause valkey-caido  # caso 3: Valkey caído durante la pausa
./local-stack/stack.sh e2e-pause reasignar-gps # caso 4: A le quita el GPS a la unidad compartida
./local-stack/stack.sh e2e-pause todos         # los cuatro, en ese orden
```

1. **Corte por pausa** (sin argumento). A comparte, B obtiene 200 en
   `/communications/latest` y abre el WebSocket con `e2e/ws_watch.py` (`websockets`).
   Después A pausa. En 10 s o menos B debe recibir 401 y el cierre 1008. Una aserción
   aparte exige además que el cierre 1008 llegue en 7 s o menos (criterio 3 de 05d).
2. **`extension`**. A extiende `expires_at` y B sigue recibiendo 200 durante al menos
   12 s, también con el token emitido antes de extender. El WebSocket no se corta, y
   al final B lo cierra con 1000.
3. **`valkey-caido`**. `docker stop teams-local-valkey`, A pausa (2xx) y la fila queda
   pendiente en `revocation_outbox`. Luego `docker start teams-local-valkey`. La
   siguiente emisión de B vacía el outbox, escribe `dt:scope:<ref>:revoked` y el scope
   nuevo no incluye la unidad. Solo se para y arranca `teams-local-valkey`, y el guion
   comprueba con `docker ps` que ningún otro contenedor cambió.
4. **`reasignar-gps`** (NEXUS-S3-BLK-02). A comparte, B obtiene 200 y abre el
   WebSocket. Después A desasigna el GPS con `DELETE /unit-devices/{id}`, sin pausar el
   share. En 10 s o menos B debe recibir 401 y el cierre 1008. B pide además otro data
   token, y siscom-api debe responder 401 o 403 para ese GPS. El caso mide el
   `DELETE`, que es lo que corta a B; no asigna el GPS a otra unidad, porque la siembra
   solo le da una a A. Al terminar, pase o falle, A pausa el share y vuelve a asignar el GPS a su
   unidad (`POST /unit-devices`). Si el guion aborta, lo hace una trap `EXIT`. Si tampoco
   se pudo, `./local-stack/stack.sh seed` lo restaura.

Toda la ejecución corre bajo un techo de `perl alarm` (`TEAMS_E2E_TIMEOUT`, 180 s por
defecto). Si se agota, el guion sale con **142**. Los demás códigos son 0 si pasa, 1 si
falla una aserción y 2 si el uso es incorrecto. La salida queda también en
`local-stack/e2e-evidence/e2e-pause-<ts>.log`, que git ignora, con los tokens
recortados. Ejecutarlo contra el stack y pegar la evidencia es NEXUS-S3-05c-b.

Salida esperada del caso 1 (las horas, los ids y los deltas varían):

```text
[2026-12-13T18:00:00.000Z] preparación: login de A (a@teams.example.com)
[2026-12-13T18:00:00.250Z] preparación: login de B (b@teams.example.com)
…
[2026-12-13T18:00:01.100Z] paso 1: A comparte la unidad <unit_id> (expires_at …)
[2026-12-13T18:00:01.300Z] paso 2: B obtiene HTTP 200 en /devices/<device_ref>/communications/latest
[2026-12-13T18:00:01.700Z] paso 3: B abrió el WS (subprotocolo siscom.data-token.v1)
[2026-12-13T18:00:02.000Z] paso 4: A pausa el share <share_id>
[2026-12-13T18:00:02.100Z] PATCH respondió 200 (status paused)
[2026-12-13T18:00:06.900Z] paso 5: B recibe HTTP 401 en communications/latest
[2026-12-13T18:00:07.050Z] paso 5: el WS de B se cerró con código 1008 (…)
[2026-12-13T18:00:07.055Z] ✅ delta(pausa → 401) = 4900 ms ≤ 10000 ms
[2026-12-13T18:00:07.055Z] ✅ delta(pausa → cierre 1008) = 5050 ms ≤ 10000 ms
[2026-12-13T18:00:07.055Z] ✅ delta(pausa → cierre 1008) = 5050 ms ≤ 7000 ms
[2026-12-13T18:00:07.060Z] ✅ e2e-pause corte: pasa
```

Los demás casos terminan con `✅ e2e-pause <caso>: pasa`. En `reasignar-gps` los deltas
se miden desde el `DELETE`: `✅ delta(desasignación → 401) = … ms ≤ 10000 ms` y
`✅ delta(desasignación → cierre 1008) = … ms ≤ 10000 ms`. El caso con Valkey caído imprime antes las
comprobaciones de `revocation_outbox` sin filas de B, `EXISTS dt:scope:<ref>:revoked = 1`
y `docker ps` sin otros contenedores cambiados.

## Notas y limitaciones conocidas

- **Snapshot.** `initdb` informa de `6 errores no benignos`, todos en
  `10-public.sql`. La causa es que el snapshot usa el dominio `public.vehicle_class_t` sin
  definirlo, así que `unit_fuel_profile` y sus dependientes no se crean. admin-api no usa esa
  tabla, por lo que no afecta a Teams. El arreglo corresponde al snapshot (`tests/schema`) y no
  a este stack.
- **Valkey.** El resolvedor tiene además `+exists` respecto de
  `valkey-docker/valkey.conf.template`. Sin ese permiso, `scope_store.is_revoked` de
  siscom-api responde 503 en cada petición.
- **siscom-api.** Su imagen añade `greenlet` porque SQLAlchemy 2.1 ya no lo trae. La capa sobra
  cuando siscom-api pida `SQLAlchemy[asyncio]`.
- **Sin SES ni Kafka.** El correo falla rápido (SES apunta a `127.0.0.1:1`) y siscom-api
  reporta Kafka caído en `/health` pero responde 200.
- `admin-api.Dockerfile` tiene su propio `.dockerignore`. El `Dockerfile` raíz hace
  `COPY . .` sin `.dockerignore` y se llevaría `.env` y `.venv`.

## Pruebas

`tests/test_local_stack.py` comprueba sin Docker los contratos de este
directorio: ids deterministas, siembra idempotente (solo `INSERT … ON CONFLICT`),
escenario A/B/C/D, puertos solo en loopback, `DATA_TOKEN_ENFORCED=true`, mismo
`kid` en emisor y verificador, y que `migrate.sh` estampe una revisión que existe.

`tests/test_local_stack_e2e_pause.py` corre `bash -n` sobre `stack.sh` (y
`shellcheck` si está instalado), comprueba que `e2e-pause --help` sale con 0 y
menciona los cuatro casos, 401, 1008, 142 y el límite de 7 s del cierre, y que el guion no nombra la VPN ni
dominios de producción. Además prueba `e2e/ws_watch.py` contra un servidor
`websockets.serve` en 127.0.0.1: si el servidor cierra con 1008, el vigía sale
con 0; si cierra con 1000, sale con 1.
