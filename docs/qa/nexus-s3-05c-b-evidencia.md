# NEXUS-S3-05c-b — Evidencia del guion E2E en el stack local

Stack local levantado desde `sprint-4` con `scripts/review.sh up`. Solo
127.0.0.1; ningún host de producción ni la VPN.

## T6 — `scripts/review.sh up` (2026-12-20T04:30:49Z → 04:31:36Z, exit 0)

### Antes de levantar

- `local-stack/.env`: `-rw-------` (600), ignorado por `.gitignore:38:.env`,
  no trackeado (`git ls-files --error-unmatch` falla).
- Contenedores protegidos (id, estado, `StartedAt`) capturados con
  `docker inspect`: siscom-admin-db-local, siscom-test-pg, s203-verify-pg,
  redpanda-0, clash_postgres y los 16 `nexus-demo-*` (21 en total).
- Postgres de Homebrew en :5432: PID 1375,
  `/opt/homebrew/opt/postgresql@17/bin/postgres`, escuchando en
  127.0.0.1:5432 y [::1]:5432.

### Salida (recortada; se omite el log de `docker build`)

```text
📌 admin-api  HEAD      fde299c400f9cd70f25aca9c832965522a33a8a4
📌 admin-api  sprint-4  4123ef5101fe87d57f77109a0643f1bf378b252a
📌 siscom-api sprint-4  ae17a1c375a4ad648ee91505c9f956c16c61440c  (~/code/siscom-api)
📦 SISCOM_API_DIR=$TMPDIR/siscom-review/siscom-api-ae17a1c375a4ad648ee91505c9f956c16c61440c
🌐 admin-api  http://127.0.0.1:8090
🌐 siscom-api http://127.0.0.1:8000
teams-local-migrate  | 051_data_token_scope_refs (head)
seed: A a@teams.example.com (owner de Org A) — unidad A device_ref=ab30fed2-0997-5769-8169-f7aa2d365461
seed: B b@teams.example.com (owner de Org B) — unidad B device_ref=d774e31a-e5ee-5a94-b0e1-a0616aa8985f
seed: C c@teams.example.com (member de Org A) — sin unidades
seed: D d@teams.example.com (owner de Org D) — unidad D device_ref=d6bf41c2-d0fb-5a9a-9509-ff0f761efb71
 Container teams-local-admin-api  Recreated
 Container teams-local-siscom-api  Recreated
✅ admin-api 200 — http://127.0.0.1:8090/health
✅ siscom-api 200 — http://127.0.0.1:8000/health
✅ docker ps: ningún contenedor ajeno cambió (38 intactos)
✅ admin-api 200 — http://127.0.0.1:8090/health
✅ siscom-api 200 — http://127.0.0.1:8000/health
```

### Después de levantar

- `alembic_version` en `teams-local-postgres`: `051_data_token_scope_refs`.
- `scripts/review.sh status`: los 5 servicios del stack `healthy`;
  admin-api y siscom-api recreados con las imágenes de este HEAD y de
  siscom-api@sprint-4.
- Contenedores protegidos: `diff` antes/después vacío (21 idénticos en id,
  estado y `StartedAt`).
- :5432: `lsof` antes/después idéntico (mismo PID 1375 de Homebrew).
- `local-stack/.env`: sigue en `-rw-------`; `git status --porcelain` vacío
  (solo aparece con `--ignored` como `!! local-stack/.env`).

Nota: valkey, postgres y cognito no se recrearon (ya estaban arriba con el
mismo `.env`); solo se reconstruyeron y recrearon admin-api y siscom-api.

## T7 — `./local-stack/stack.sh e2e-pause todos` (2026-12-20T04:32:54Z → 04:33:28Z, exit 0)

### Prerrequisitos en el host

- `python3` 3.12 (Homebrew) con `websockets` 17.4 instalado con
  `pip install --user` (en `~/Library/Python/3.12`).
- `curl` 8.7.1 y `perl` 5.34.1 (los de macOS).
- admin-api :8090 y siscom-api :8000 responden 200 en `/health` (stack de T6).

### Comando y código de salida

```text
$ ./local-stack/stack.sh e2e-pause todos > /tmp/e2e-todos.out 2>&1; rc=$?; echo "EXIT=$rc"
EXIT=0
```

Salió con 0, no con 142: el techo de 180 s no se agotó (todo tardó unos 34 s). Pasaron
los tres casos al primer intento y no hubo que corregir el script ni el backend.

### Salida completa con marcas de tiempo

Los data tokens salen truncados (`v4.public.ey……`) por el filtro del guion. El log
completo está en `local-stack/e2e-evidence/e2e-pause-20261220T043254881Z.log`,
que git ignora (`.gitignore:72`).

```text
evidencia: local-stack/e2e-evidence/e2e-pause-20261220T043254881Z.log
[2026-12-20T04:32:54.912Z] preparación: login de A (a@teams.example.com)
[2026-12-20T04:32:55.045Z] preparación: login de B (b@teams.example.com)
[2026-12-20T04:32:55.187Z] preparación: A creó el team 'e2e-pause 20261220T043255122-64038' (8b37e567-b059-4832-b44f-565f5e692f92)
[2026-12-20T04:32:55.255Z] preparación: A creó la invitación
[2026-12-20T04:32:55.306Z] preparación: B aceptó (member 93c13a5f-cb77-43ff-940f-a096bc3efb5a)
[2026-12-20T04:32:55.408Z] preparación: GET /teams/{id}/shares vacío para B (pertenecer no es compartir)
[2026-12-20T04:32:55.521Z] preparación: unidad de A b5d87161-1351-5fd1-8dd9-e2137c75a556 → device_ref ab30fed2-0997-5769-8169-f7aa2d365461
[2026-12-20T04:32:55.558Z] paso 1: A comparte la unidad b5d87161-1351-5fd1-8dd9-e2137c75a556 (expires_at 2026-12-20T05:32:55.536348+00:00)
[2026-12-20T04:32:55.633Z] share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec creado (status active)
[2026-12-20T04:32:55.689Z] B obtuvo data token v4.public.ey……
[2026-12-20T04:32:55.760Z] paso 2: B obtiene HTTP 200 en /devices/ab30fed2-0997-5769-8169-f7aa2d365461/communications/latest
[2026-12-20T04:32:56.120Z] paso 3: B abrió el WS (subprotocolo siscom.data-token.v1)
[2026-12-20T04:32:56.134Z] paso 4: A pausa el share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec
[2026-12-20T04:32:56.194Z] PATCH respondió 200 (status paused)
[2026-12-20T04:32:56.218Z] paso 5: B recibe HTTP 401 en communications/latest
[2026-12-20T04:33:00.975Z] paso 5: el WS de B se cerró con código 1008 (Data token revoked; t_epoch servidor-cliente 1797741180.885)
[2026-12-20T04:33:00.999Z] ✅ delta(pausa → 401) = 84 ms ≤ 10000 ms
[2026-12-20T04:33:01.013Z] ✅ delta(pausa → cierre 1008) = 4841 ms ≤ 10000 ms
[2026-12-20T04:33:01.027Z] ✅ delta(pausa → cierre 1008) = 4841 ms ≤ 7000 ms
[2026-12-20T04:33:01.041Z] ✅ e2e-pause corte: pasa
[2026-12-20T04:33:01.082Z] paso 1: A reanuda el share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec con expires_at corto 2026-12-20T04:35:01.054643+00:00
[2026-12-20T04:33:01.166Z] share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec activo (expires_at 2026-12-20T04:35:01.054643Z)
[2026-12-20T04:33:01.228Z] B obtuvo data token v4.public.ey…… (antes de extender)
[2026-12-20T04:33:01.277Z] paso 2: B obtiene HTTP 200 en /devices/ab30fed2-0997-5769-8169-f7aa2d365461/communications/latest
[2026-12-20T04:33:01.668Z] paso 3: B abrió el WS (subprotocolo siscom.data-token.v1)
[2026-12-20T04:33:01.693Z] paso 4: A extiende el share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec: expires_at 2026-12-20T04:35:01.054643+00:00 → 2026-12-20T05:35:01.054643+00:00 (+1 h)
[2026-12-20T04:33:01.802Z] PATCH respondió 200 (status active, expires_at 2026-12-20T05:35:01.054643Z)
[2026-12-20T04:33:01.855Z] B obtuvo data token v4.public.ey…… (después de extender)
[2026-12-20T04:33:14.689Z] paso 5: B siguió con HTTP 200 en 12 sondeos (token de antes y de después de extender) durante 12898 ms (inicio del último sondeo) ≥ 12000 ms; el WS sigue abierto, sin close
[2026-12-20T04:33:23.534Z] paso 6: B cerró el WS de forma limpia (código 1000, eco del servidor 1000)
[2026-12-20T04:33:23.549Z] ✅ extensión: sin 401 ni cierre 1008 durante 12898 ms
[2026-12-20T04:33:23.564Z] ✅ e2e-pause extension: pasa
[2026-12-20T04:33:23.799Z] foto de contenedores antes (ajenos y teams-local-* salvo teams-local-valkey): 43 contenedores
[2026-12-20T04:33:23.840Z] paso 1: A reanuda el share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec (expires_at 2026-12-20T05:33:23.813712+00:00)
[2026-12-20T04:33:24.007Z] B obtiene HTTP 200 en /devices/ab30fed2-0997-5769-8169-f7aa2d365461/communications/latest (data token v4.public.ey……, scope_ref f83d264a-b764-4e95-9945-0b0f46833c19)
[2026-12-20T04:33:24.093Z] paso 2: docker stop teams-local-valkey
[2026-12-20T04:33:24.437Z] teams-local-valkey parado (estado: exited unhealthy)
[2026-12-20T04:33:24.455Z] paso 3: A pausa el share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec con teams-local-valkey parado
[2026-12-20T04:33:25.371Z] PATCH respondió 200 (status paused): el commit no dependió de Valkey
[2026-12-20T04:33:25.537Z] paso 4: revocation_outbox: 1 fila(s) pendiente(s) de B (motivo paused)
[2026-12-20T04:33:25.553Z] paso 5: docker start teams-local-valkey
[2026-12-20T04:33:28.040Z] teams-local-valkey healthy
[2026-12-20T04:33:28.134Z] Valkey volvió sin claves (sin persistencia): EXISTS dt:scope:f83d264a-b764-4e95-9945-0b0f46833c19:revoked = 0 antes de emitir
[2026-12-20T04:33:28.155Z] paso 6: B pide POST /auth/data-token
[2026-12-20T04:33:28.246Z] B obtuvo data token v4.public.ey…… (scope_ref 533af830-f779-4120-9065-75fb7c582566)
[2026-12-20T04:33:28.320Z] ✅ revocation_outbox sin filas pendientes de B tras la emisión
[2026-12-20T04:33:28.395Z] ✅ valkey-cli --user dt_resolver EXISTS dt:scope:f83d264a-b764-4e95-9945-0b0f46833c19:revoked = 1
[2026-12-20T04:33:28.459Z] ✅ HGET dt:scope:533af830-f779-4120-9065-75fb7c582566:dev ab30fed2-0997-5769-8169-f7aa2d365461 vacío: el scope nuevo de B no incluye la unidad
[2026-12-20T04:33:28.494Z] ✅ siscom-api responde 403 a B con el token nuevo para ab30fed2-0997-5769-8169-f7aa2d365461
[2026-12-20T04:33:28.678Z] ✅ docker ps: solo se tocó teams-local-valkey; ningún otro contenedor cambió
[2026-12-20T04:33:28.692Z] ✅ e2e-pause valkey-caido: pasa
[2026-12-20T04:33:28.705Z] ✅ e2e-pause todos: pasan los tres casos
```

### Lectura frente a los criterios

| Criterio | Evidencia | Resultado |
| --- | --- | --- |
| 1. `e2e-pause` termina sin 142 | `EXIT=0` | ✅ |
| 2a. B recibe 401 en ≤10 s | pausa 04:32:56.134 → 401 04:32:56.218 (84 ms) | ✅ |
| 2b. Cierre 1008 en ≤10 s | pausa 04:32:56.134 → 1008 04:33:00.975 (4841 ms) | ✅ |
| 2c. Si A extiende, B sigue con 200 | 12 sondeos con 200 durante 12898 ms, el WS sigue abierto y se cierra limpio con 1000 | ✅ |
| 2d. Con Valkey caído, la siguiente emisión escribe `:revoked` | outbox con 1 fila pendiente → tras POST /auth/data-token, 0 filas y `EXISTS …:revoked = 1`; `:revoked` daba 0 antes de emitir | ✅ |
| 3. (05d) Cierre 1008 en ≤7 s | 4841 ms ≤ 7000 ms | ✅ |

En `valkey-caido` solo se paró y arrancó `teams-local-valkey`, y la foto de
`docker ps` de antes y después sale igual para los otros 43 contenedores.

## T8 — Evidencia para pegar en la historia

Bloque listo para pegar en NEXUS-S3-05c-b. Sale de
`local-stack/e2e-evidence/e2e-pause-20261220T043254881Z.log`
(sha256 `65b3fef8cf9e66c26d610bbcad805edb266bead3715fedac443c7499afc79614`).
Los tokens ya vienen recortados por el guion (`v4.public.ey……`) y no se copió
nada de `local-stack/.env`.

### Qué se verificó antes de pegar

- El bloque de T7 coincide línea a línea con el log (`diff` vacío; solo se
  quitó el prefijo absoluto del worktree en la primera línea).
- Ninguno de los valores de `local-stack/.env` (los de ≥6 caracteres) aparece en
  este documento ni en el log (`grep -F` valor por valor, sin imprimirlos).
- Ningún `v4.public.` con más de dos caracteres tras el prefijo, ningún
  `eyJ…` largo ni ningún `Bearer` (`grep -E`).
- Las imágenes que corrieron el guion se construyeron en T6 desde admin-api
  `fde299c`. Después de ese commit solo cambió este archivo de `docs/`, así que el
  código es el mismo que en `HEAD`. Los contenedores admin-api y siscom-api se
  crearon a las 04:30:58Z, antes del guion (04:32:54Z), y no se recrearon después.
  `teams-local-valkey` arrancó a las 04:33:25.58Z, que es el `docker start` del
  paso 5.

### Para la historia

```text
NEXUS-S3-05c-b — e2e-pause en el stack local (solo 127.0.0.1), 2026-12-20

SHA
  admin-api  imagen   fde299c400f9cd70f25aca9c832965522a33a8a4  (HEAD de la historia; contiene sprint-4)
  admin-api  sprint-4 4123ef5101fe87d57f77109a0643f1bf378b252a
  siscom-api sprint-4 ae17a1c375a4ad648ee91505c9f956c16c61440c
  alembic    051_data_token_scope_refs (head)

Comandos
  scripts/review.sh up                       → exit 0 (04:30:49Z → 04:31:36Z)
  ./local-stack/stack.sh e2e-pause todos     → EXIT=0, no 142 (04:32:54Z → 04:33:28Z)

corte
[04:32:56.134Z] paso 4: A pausa el share aa6e6e2a-5af3-4103-8e4b-3ea99bc60cec
[04:32:56.194Z] PATCH respondió 200 (status paused)
[04:32:56.218Z] paso 5: B recibe HTTP 401 en communications/latest
[04:33:00.975Z] paso 5: el WS de B se cerró con código 1008 (Data token revoked)
[04:33:00.999Z] ✅ delta(pausa → 401) = 84 ms ≤ 10000 ms
[04:33:01.013Z] ✅ delta(pausa → cierre 1008) = 4841 ms ≤ 10000 ms
[04:33:01.027Z] ✅ delta(pausa → cierre 1008) = 4841 ms ≤ 7000 ms
[04:33:01.041Z] ✅ e2e-pause corte: pasa

extension
[04:33:01.693Z] paso 4: A extiende el share: expires_at 04:35:01Z → 05:35:01Z (+1 h)
[04:33:01.802Z] PATCH respondió 200 (status active)
[04:33:14.689Z] paso 5: B siguió con HTTP 200 en 12 sondeos durante 12898 ms ≥ 12000 ms; el WS sigue abierto, sin close
[04:33:23.534Z] paso 6: B cerró el WS de forma limpia (código 1000, eco del servidor 1000)
[04:33:23.564Z] ✅ e2e-pause extension: pasa

valkey-caido
[04:33:23.799Z] foto de contenedores antes (ajenos y teams-local-* salvo teams-local-valkey): 43 contenedores
[04:33:24.093Z] paso 2: docker stop teams-local-valkey
[04:33:25.371Z] PATCH respondió 200 (status paused): el commit no dependió de Valkey
[04:33:25.537Z] paso 4: revocation_outbox: 1 fila(s) pendiente(s) de B (motivo paused)
[04:33:28.040Z] teams-local-valkey healthy
[04:33:28.134Z] EXISTS dt:scope:f83d264a-b764-4e95-9945-0b0f46833c19:revoked = 0 antes de emitir
[04:33:28.155Z] paso 6: B pide POST /auth/data-token
[04:33:28.320Z] ✅ revocation_outbox sin filas pendientes de B tras la emisión
[04:33:28.395Z] ✅ valkey-cli --user dt_resolver EXISTS dt:scope:f83d264a-b764-4e95-9945-0b0f46833c19:revoked = 1
[04:33:28.494Z] ✅ siscom-api responde 403 a B con el token nuevo
[04:33:28.678Z] ✅ docker ps: solo se tocó teams-local-valkey; ningún otro contenedor cambió
[04:33:28.692Z] ✅ e2e-pause valkey-caido: pasa
[04:33:28.705Z] ✅ e2e-pause todos: pasan los tres casos

Criterios: 1 ✅ (EXIT=0) · 2 ✅ (401 en 84 ms, 1008 en 4841 ms, 200 durante 12898 ms con cierre 1000, :revoked = 1 tras emitir) · 3 ✅ (1008 en 4841 ms ≤ 7000 ms)
```

La salida completa, con todas las líneas y las marcas de tiempo de fecha
completa, está en el bloque de T7.

## T9 — `scripts/review.sh down` y limpieza (2026-12-20T05:01:12Z → 05:01:16Z, exit 0)

Antes y después del `down` se tomó una foto de `docker inspect` de todos los
contenedores (`{{.Id}} {{.Name}} {{.State.Status}} {{.State.StartedAt}}`), de
`docker network ls`, `docker volume ls` y `docker image ls`, y se compararon con
`comm` y `diff`.

### Salida de `scripts/review.sh down`

```text
 Container teams-local-siscom-api  Removed
 Container teams-local-admin-api  Removed
 Container teams-local-migrate  Removed
 Container teams-local-postgres  Removed
 Container teams-local-valkey  Removed
 Container teams-local-cognito  Removed
 Network siscom-teams-local  Removed
EXIT=0
```

### Qué cambió en Docker

| Recurso     | Antes | Después | Diferencia                                                   |
| ----------- | ----- | ------- | ------------------------------------------------------------ |
| Contenedores | 44   | 38      | solo se quitaron los 6 `teams-local-*` (lista abajo)         |
| Ajenos      | 38    | 38      | idénticos: mismo id, nombre, estado y `StartedAt` (`diff` vacío) |
| Redes       | —     | —       | solo se quitó `siscom-teams-local`                           |
| Volúmenes   | —     | —       | sin cambios; se conservan `siscom-teams-local_pg-data` y `siscom-teams-local_cognito-data` |
| Imágenes    | —     | —       | sin cambios (`siscom-teams-local/admin-api:local` y `/siscom-api:local` siguen) |

Contenedores quitados (id corto, nombre, estado previo):

```text
33234eaff68d /teams-local-siscom-api running
3b16924b7fbe /teams-local-migrate    exited
b8a3c6daeee9 /teams-local-postgres   running
e1c26315b8de /teams-local-valkey     running
e8a9d0a653d0 /teams-local-admin-api  running
f321f053dad1 /teams-local-cognito    running
```

`docker ps -a --filter name=teams-local-` queda en 0. No se tocó ningún
contenedor ajeno. Antes y después siguieron igual `siscom-admin-db-local`,
`clash_postgres`, `cabo-postgres`, `redpanda-0` y los `nexus-demo-*`.

### Directorio temporal de siscom-api

- Ruta (`pwd -P`): `$TMPDIR/siscom-review` →
  `/private/var/folders/…/T/siscom-review`, con una sola entrada
  `siscom-api-ae17a1c375a4ad648ee91505c9f956c16c61440c` (1.2 MB). Su
  `.review-sha` es `ae17a1c…`, el `sprint-4` de siscom-api de T6–T8.
- Se borró con `rm -rf` solo después de comprobar que la ruta resuelta estaba
  bajo `$TMPDIR/siscom-review`. Después, `ls` responde `No such file or directory`.
- No se tocaron el repo `~/code/siscom-api` ni su rama: `git archive` solo había
  leído objetos.
- El guion sí deja otros temporales, los `e2e-ws.*` de `$TMPDIR`, pero no son
  de esta corrida: `e2e-pause` los borra en todos los caminos y los que hay son
  de otras sesiones. No se tocan.

`local-stack/.env` (600, ignorado por git) se conserva para el próximo `up`.

## T10 — Validación (equivalente de `make validate`, sin `docker build`)

| Paso | Comando | Resultado |
| ---- | ------- | --------- |
| Lint | `.venv/bin/ruff check .` | `All checks passed!` |
| Formato | `.venv/bin/black --check app/ tests/` | `406 files would be left unchanged.` |
| Suite | `PGTZ=UTC OTEL_SDK_DISABLED=true .venv/bin/python -m pytest tests/ -q -p no:cacheprovider` | `2160 passed, 6 skipped` en 392.77 s, exit 0 |
| Cobertura | (la misma corrida) | 82.30 % (umbral de pyproject 65 %; la historia exige ≥80 %) |

Antes de la suite se corrigió la carrera del WS falso en
`tests/test_local_stack.py`: `FAKE_CLOSE_AFTER` ahora cuenta desde la extensión
(cuando el PATCH escribe `FAKE_EXT`), igual que la ventana del guion, así que la
carga de la máquina entre abrir y extender ya no se come el margen.

### Nota de migración (`python scripts/nota-de-migracion.py v1.69.0 --md`)

**Migraciones**

- `048_team_shares_y_vigencias`
- `050_revocation_outbox`
- `049_membresias_terminadas`
- `051_data_token_scope_refs`

Cabeza: `047_politica_de_versiones` → `051_data_token_scope_refs`

**Rollback**

1. **Casi siempre basta revertir la imagen.** Las migraciones son aditivas
   (expand/contract); el código anterior convive con el esquema nuevo.
2. **Solo si hace falta revertir también el esquema**, y antes de desplegar el
   tag viejo:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 047_politica_de_versiones
   ```

   Sin este paso, desplegar un tag anterior falla con
   `Can't locate revision identified by '051_data_token_scope_refs'`.
   ⚠️ El downgrade borra lo que la migración creó.

Las 048–050 vienen de historias ya integradas en `sprint-4`; la única de esta
historia es la 051 (c89d107).
