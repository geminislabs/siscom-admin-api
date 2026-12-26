# API de Teams y Members

## Descripcion

Este modulo administra equipos, membresias, reglas de visibilidad, invitaciones y eventos de emergencia.

## Autenticacion

- Endpoints bajo `/api/v1/teams/*`: JWT Bearer requerido.
- Endpoints publicos de invitacion:
  - `GET /api/v1/invites/{token}` no requiere JWT.
  - `POST /api/v1/invites/{token}/accept` requiere JWT.
- Endpoints internos (`/api/v1/internal/teams/*`): token interno (dependencia `get_auth_for_gac_admin`).

## Formato de respuesta

Todos los endpoints del modulo responden con envelope:

```json
{
  "data": {},
  "meta": {}
}
```

`meta` solo aparece en listados paginados.

## Enums

### Team type

- `FAMILY`
- `WORKFORCE`
- `FRIENDS`
- `EMERGENCY`
- `TEMPORARY`
- `TRAVEL`
- `EVENT`

### Team status

- `ACTIVE`
- `SUSPENDED`
- `EXPIRED`
- `DELETED`

### Team role

- `OWNER`
- `ADMIN`
- `MEMBER`
- `DEPENDENT`
- `EMPLOYEE`
- `VIEWER`
- `EMERGENCY_CONTACT`
- `GUEST`

### Visibility access_mode

- `ALWAYS`
- `SCHEDULED`
- `ON_DEMAND`
- `EMERGENCY_ONLY`

### Invite method

- `QR`
- `LINK`
- `EMAIL`
- `PHONE`

### Emergency type

- `SOS`
- `PANIC`
- `ACCIDENT`
- `MEDICAL`
- `OTHER`

### Emergency status

- `ACTIVE`
- `RESOLVED`
- `CANCELLED`

## Teams

### POST /api/v1/teams

Crea un team y agrega automaticamente al creador como `OWNER`.

Request:

```json
{
  "name": "Familia Cabrera",
  "type": "FAMILY",
  "timezone": "America/Mexico_City",
  "expires_at": null,
  "auto_delete_at": null,
  "metadata": {}
}
```

Reglas:

- `type` debe ser enum valido.
- `timezone` debe ser IANA valida.
- `expires_at` y `auto_delete_at` deben ser futuras.
- Si ambas fechas existen, `auto_delete_at > expires_at`.

### GET /api/v1/teams

Lista teams donde el usuario autenticado tiene membresía vigente (`active_member_filter()`). `member_count` cuenta únicamente los miembros vigentes.

Query params:

- `status` (opcional)
- `type` (opcional)
- `include_deleted` (default `false`)
- `page` (default `1`, min `1`)
- `page_size` (default `50`, min `1`, max `100`)

Response (resumen):

```json
{
  "data": [
    {
      "id": "uuid",
      "name": "Familia Cabrera",
      "type": "FAMILY",
      "status": "ACTIVE",
      "timezone": "UTC",
      "expires_at": null,
      "my_role": "OWNER",
      "member_count": 3
    }
  ],
  "meta": {
    "page": 1,
    "page_size": 50,
    "total": 1
  }
}
```

### GET /api/v1/teams/{team_id}

Retorna detalle de team, miembros y reglas activas.

Permiso: miembro del team.

### PATCH /api/v1/teams/{team_id}

Actualiza `name`, `timezone`, `expires_at`, `auto_delete_at`, `metadata`.

Permiso: `OWNER` o `ADMIN`.

Reglas:

- No se permite actualizar si el team esta `DELETED`.
- Validaciones de fechas aplican igual que en create.
- **Team vencido** (status `EXPIRED`, o `expires_at` ya pasado aunque siga `ACTIVE`)
  y el payload trae `expires_at`: primero se **depura** el team (ver
  [Depuracion del team](#depuracion-del-team-nexus-s3-05b2)) y despues se aplica la
  fecha, en la misma transaccion. Si el status era `EXPIRED` y la nueva fecha es
  futura, el team **revive** como `ACTIVE`, solo con sus `OWNER`.
- `PATCH` **nunca levanta una suspension**: un team `SUSPENDED` sigue `SUSPENDED`
  aunque reciba un `expires_at` futuro. Solo `POST /activate` lo reactiva.
- **Team vigente:** `PATCH` no depura nada. Si acorta `expires_at`, revoca los shares
  activos del team (ver [Acortar y alargar relojes](#acortar-y-alargar-relojes-nexus-s3-05b2));
  si lo alarga o lo quita (`null`), no revoca nada.

### POST /api/v1/teams/{team_id}/suspend

Permiso: **solo `OWNER`**.

- `ADMIN` (y cualquier otro rol del team) recibe `403` con
  `detail: "Solo el OWNER puede suspender el team"`.
- La marca se comprueba antes que el rol: un usuario de otra cuenta recibe el mismo
  `403` de siempre (no miembro o `TENANT_MISMATCH`), nunca `404`. En ningun caso de
  `403` cambia el team ni sus filas.
- Solo se suspenden teams `ACTIVE` (si no, `400`).

Efecto, en una sola transaccion: **depura** el team (ver
[Depuracion del team](#depuracion-del-team-nexus-s3-05b2)) y pasa el status a
`SUSPENDED`. El evento `TEAM_SUSPENDED` se publica despues del commit.

### POST /api/v1/teams/{team_id}/activate

Permiso: `OWNER` o `ADMIN`.

Request opcional:

```json
{
  "expires_at": "2027-12-31T23:59:59Z"
}
```

Reglas:

- No activa si el team esta `DELETED`.
- Si `expires_at` esta en el pasado, responde conflicto.
- Si el team esta vencido por reloj y no se envia un `expires_at` nuevo, responde
  `400`.
- Si el team **no esta `ACTIVE`** (`SUSPENDED` o `EXPIRED`) o esta vencido por reloj,
  antes de revivirlo se **depura** (ver
  [Depuracion del team](#depuracion-del-team-nexus-s3-05b2)). Despues aplica el
  `expires_at` nuevo y pasa a `ACTIVE`, todo en un unico commit: el team **revive
  solo con sus `OWNER`**. Los antiguos miembros y viewers tienen que ser reinvitados
  y los shares creados de nuevo.
- Esto vale tambien para un team que vencio por reloj mientras estaba suspendido.
- Activar un team ya `ACTIVE` y vigente no depura nada.

### POST /api/v1/teams/{team_id}/expire

Permiso: `OWNER` o `ADMIN`.

Regla: solo expira si status es `ACTIVE` y `expires_at <= now`.

Efecto, en una sola transaccion: **depura** el team y pasa a `EXPIRED`.

### DELETE /api/v1/teams/{team_id}

Permiso: `OWNER`.

Realiza eliminacion logica (`status = DELETED`), precedida de la **depuracion** del
team en la misma transaccion. El evento `TEAM_DELETED` se publica despues del commit.

### Depuracion del team (NEXUS-S3-05b2)

Suspender, vencer (`/expire`), borrar y revivir un team vencido o suspendido
(`/activate`, `PATCH` con `expires_at`) depuran el team en la misma transaccion que
cambia su status:

1. **Membresias:** toda membresia no terminada cuyo rol no es `OWNER` se termina
   (`ended_at = now`, `ended_reason = "team_purged"`). Los `OWNER` conservan la suya.
2. **Shares:** **todos** los shares del team que no estan `revoked` (tambien los de
   los `OWNER`) pasan a `revoked`.
3. **Invitaciones:** todas las invitaciones activas del team se desactivan
   (`is_active = false`); su token deja de servir.

Garantias:

- Nada se borra: las filas de `team_members` y `team_shares` se conservan como
  historial (el conteo nunca baja).
- Es idempotente: depurar un team ya depurado no cambia nada.
- La revocacion en Valkey (`dt:scope:<ref>:revoked`) ocurre **despues del commit**,
  via `revocation_outbox`. Si Valkey falla, las filas quedan pendientes y se vacian al
  inicio del siguiente `POST /auth/data-token`, antes de emitir el token. El token
  nuevo de un ex-viewer ya no incluye las unidades que le compartian.

### Acortar y alargar relojes (NEXUS-S3-05b2)

Acortar un reloj revoca en el acto; alargarlo no revoca nada.

| Cambio | Efecto | `reason` en `revocation_outbox` |
| ------ | ------ | ------------------------------- |
| Acortar `teams.expires_at` (de `null` a una fecha, o a una fecha anterior) | Se revoca el alcance de los viewers de todos los shares `active` del team | `team_shortened` |
| Acortar `members.expires_at` de una membresia viva (`PATCH .../members/{member_id}`) | Se revoca el alcance del propio miembro y el de los viewers de sus shares `active` | `membership_shortened` |
| Alargar cualquiera de los dos, o quitarlo (`null`) | No revoca nada | — |

- Si en la misma transaccion la membresia ademas termina (`ended_at` pasa a tener
  valor), gana el fin de membresia (`membership_ended`) y no se encola
  `membership_shortened` duplicado.
- Igual que en la depuracion, la escritura en Valkey ocurre solo despues del commit.

## Members

### GET /api/v1/teams/{team_id}/members

Permiso: miembro vigente del team.

Muestra **solo los miembros vigentes** del team (`active_member_filter()`: membresías sin `ended_at` y con `expires_at` nulo o futuro). Las membresías terminadas o vencidas se conservan en historial pero no aparecen en este listado.

Response:

```json
{
  "data": [
    {
      "id": "uuid",
      "team_id": "uuid",
      "user_id": "uuid",
      "display_name": "María Cabrera",
      "role": "MEMBER",
      "joined_at": "2026-08-03T18:20:00Z",
      "metadata": {}
    }
  ]
}
```

`display_name` (el `full_name` del usuario) se resuelve con una sola consulta por listado
(`WHERE id IN (...)`), sin N+1. Es **nullable**: si el usuario referenciado ya no existe llega
como `null` — los clientes no deben asumir que hay nombre, y **nunca** deben mostrar el
`user_id` como sustituto. El endpoint no expone el email del miembro.

Este mismo objeto es el que devuelve `PATCH /members/{member_id}`.

### ~~POST /api/v1/teams/{team_id}/members~~ (eliminado)

Eliminado en NEXUS-S2-01: responde `405`. **La única forma de entrar a un team es
una invitación** (`POST /teams/{team_id}/invites` → `POST /invites/{token}/accept`),
que la persona invitada redime con su propia sesión.

### Aislamiento de tenant

Un team pertenece a una cuenta (marca, `team.account_id`). Toda operación de gestión
(`OWNER`/`ADMIN`: invitaciones, roles, reglas de visibilidad, estado del team) y toda
aceptación de invitación exigen que la organización activa del usuario pertenezca a
esa misma cuenta. Si no, `403` con `detail: "TENANT_MISMATCH"`. Un miembro de otra
cuenta (dato previo a este cambio) no puede recibir permisos (`PATCH` → `403`); solo
puede ser removido.

### PATCH /api/v1/teams/{team_id}/members/{member_id}

Permiso: `OWNER` o `ADMIN`.

Reglas:

- El miembro destino debe ser de la misma cuenta que el team (`403 TENANT_MISMATCH`).
- `ADMIN` no puede promover/degradar `OWNER`.
- No se puede degradar al ultimo `OWNER`.
- `expires_at` (futura) mueve la vigencia de la membresía; `clear_expires_at: true` la
  quita. No toca la invitación de origen. `ADMIN` no puede cambiar la de un `OWNER`.
- Si la membresía ya fue terminada (`ended_at IS NOT NULL`), responde `404`.
- Si la membresía está vencida (`expires_at <= now`), no se revive: se termina con
  `ended_reason = "membership_expired"`, se revocan sus shares, se confirma la
  transacción y responde `409` con `detail: "MEMBERSHIP_EXPIRED_REINVITE"`. Para
  volver a darle acceso hay que reinvitar a la persona.

### DELETE /api/v1/teams/{team_id}/members/{member_id}

Reglas:

- `OWNER` puede remover, excepto al ultimo `OWNER`.
- `ADMIN` solo puede remover roles no administrativos.
- Un usuario puede intentar salirse, pero no si es ultimo `OWNER`.

### GET /api/v1/teams/{team_id}/me

Retorna rol y permisos efectivos del usuario dentro del team.

## Shares (fuentes compartidas)

Qué comparte cada miembro con el team (NEXUS-S2-02, tabla `team.team_shares`,
migración `048_team_shares_y_vigencias`).

| Campo | Valores |
| ----- | ------- |
| `source_type` | `vehicle` (exige `unit_id`) \| `none` (sin `unit_id`) |
| `status` | `active` \| `paused` \| `revoked` (terminal) |
| `expires_at` | vigencia del compartir, `null` = sin caducidad |

### Reloj de tres niveles (NEXUS-S3-02)

La vigencia de un share se rige por tres relojes independientes:

| Reloj | Columna |
| ----- | ------- |
| Team | `teams.expires_at` |
| Membresía | `members.expires_at` |
| Share | `team_shares.expires_at` |

- `effective_expires_at` = el **mínimo** de los tres. `null` en un reloj = sin límite;
  si los tres son `null`, el share no caduca.
- Un reloj está vencido cuando `now >= expires_at` (el instante exacto ya cuenta como
  vencido).
- `remaining_seconds` = segundos enteros hasta `effective_expires_at`: `null` sin
  límite, `0` si ya venció (nunca negativo).
- Una fuente solo llega al team si está `active`, es `vehicle` y
  `effective_expires_at` no ha pasado (`is_effective`).

La respuesta incluye además `membership_expires_at` (vigencia del miembro), como
referencia.

Errores del reloj:

- Membresía vencida cuenta como **no-miembro**: toda operación que exige ser miembro
  responde `403` con `detail: "MEMBERSHIP_EXPIRED"`.
- Compartir en un team vencido (status `expired`, o `expires_at` ya pasado aunque el
  team siga `ACTIVE` porque el job de expiración no ha corrido) responde `400` con
  `detail: "TEAM_EXPIRED"`.

### Unidades compartidas en el data token (NEXUS-S3-04)

Al emitir un data token (`POST /auth/data-token`), el alcance del usuario incluye
las unidades que **otros** miembros le comparten hoy por sus teams. Una unidad entra
si el team está `ACTIVE` y vigente, la membresía del viewer y la de quien comparte
están vigentes, y el share es `active`, `vehicle` y `is_effective` en el instante de
la firma. Lo que el viewer comparte él mismo no cuenta.

Además, la unidad no puede estar borrada (`deleted_at`) y quien comparte tiene que
seguir siendo `owner` con membresía `ACTIVE` en la organización **actual** de la
unidad (la misma regla que [`can_share_unit`](#regla-can_share_unit)). Si deja de
serlo —la unidad se borra o se reasigna a otra organización, o pierde el rol de
owner o la membresía—, la unidad deja de entrar al reemitir el token aunque la
fila del share no haya cambiado (por ejemplo, tras un cambio hecho directamente en
la base). NEXUS-S3-05b3.

En Valkey (`dt:scope:<ref>:{dev,unit}`) esas concesiones llevan `"access": "shared"`
y la ventana `[desde, vence)`:

- `desde` = el más tardío entre la creación del share y la entrada del viewer al team
  (quien llega después no hereda el histórico anterior);
- `vence` = la menor entre `effective_expires_at` y la vigencia de la membresía del
  viewer (`null` si no hay límite).

```json
{"id":"222222222222222","windows":[{"from":"2026-11-06T12:00:00+00:00","to":"2026-11-21T12:00:00+00:00"}],"access":"shared"}
```

Lo propio gana siempre: una unidad que el usuario ya ve por derecho propio conserva
`access: full` y su ventana. `access` ausente equivale a `full`, así que lo no
compartido queda byte a byte igual que antes.

### Regla can_share_unit

Quién puede compartir una unidad en un team (NEXUS-S3-05e). Es **una sola función
pura**, `can_share_unit(db, team, user, unit)`, que usan tanto
`POST /members/{member_id}/shares` como `GET /shareable-units`. Comprueba, en este
orden:

1. La unidad existe y no tiene `deleted_at`.
2. Su cuenta (`resolve_account_id(unit.organization_id)`) es la del team.
3. `user.is_owner_of(unit.organization_id)`: el usuario es `owner` con membresía
   `ACTIVE` en la organización dueña de la unidad. Tener la unidad asignada no basta;
   `is_master` no cuenta.

Si falla 1 o 2, el POST responde `404` y la unidad nunca aparece en el listado; si
falla 3, el POST responde `403 VEHICLE_SHARE_REQUIRES_ORG_OWNER`. Una unidad está en
`GET /shareable-units` si y solo si pasa las tres comprobaciones y no tiene ya un
share vivo en el team.

### Referencias de la unidad compartida (NEXUS-S3-BLK-01)

Toda respuesta que devuelve shares (`GET /shares`, `POST .../shares` y
`PATCH /shares/{share_id}`) trae cuatro campos más, para que quien recibe el share
pueda ubicar la unidad en el mapa. Son opcionales y valen `null` por defecto
(decisión DEC-5EEBDF):

| Campo | Tipo | Fuente |
| ----- | ---- | ------ |
| `unit_ref` | uuid \| null | `units.unit_ref` de la unidad del share |
| `device_ref` | uuid \| null | `devices.device_ref` del GPS asignado **hoy** a la unidad (`unit_devices.unassigned_at IS NULL`; si hay varios, el de `assigned_at` más reciente). `null` si la unidad no tiene GPS asignado |
| `unit_name` | string \| null | nombre de la unidad |
| `plate` | string \| null | placa del `vehicle_profile`, la misma fuente que [`GET /shareable-units`](#get-apiv1teamsteam_idshareable-units) |

**Regla única de quién los ve.** Se calculan para el usuario que hace la petición,
con una sola evaluación por petición, y se llenan para un share solo si se cumplen
**todas**:

1. el share es `source_type: vehicle` e `is_effective: true`;
2. la unidad está en el alcance del usuario calculado con la **misma** función que
   alimenta su data token (`accessible_refs` / `shared_unit_windows` de
   `app/services/access_control.py`, como en
   [unidades compartidas en el data token](#unidades-compartidas-en-el-data-token-nexus-s3-04));
3. para `device_ref`, además, el GPS tiene que estar entre los devices de ese
   alcance. Si no lo está, `device_ref` va `null` aunque los otros tres se llenen.

Invariante: lo que devuelve el endpoint ⊆ lo que concede el data token del mismo
usuario en el mismo instante. El endpoint no da acceso a nada nuevo: solo dice cuál
de las referencias que el usuario ya puede usar corresponde a cada share. Las
condiciones de vigencia, membresía, marca, owner y `deleted_at` viven solo en ese
alcance; el endpoint no las repite, así que si cambia la regla del token, la
respuesta cambia con ella.

Consecuencias:

- Los shares `paused`, `revoked` o vencidos (`is_effective: false`) se siguen
  listando con su estado y vigencia, pero con los cuatro campos en `null`. Un
  `PATCH` que pausa o revoca responde con los cuatro en `null`.
- También van en `null` cuando la unidad sale del alcance aunque el share siga
  `active`: unidad borrada (`deleted_at`), quien comparte deja de ser `owner`, team
  suspendido o vencido. Quien comparte tampoco los recibe por su propio share si
  ya no tiene la unidad en su alcance.
- Si el GPS se reasigna a otra unidad, la siguiente petición trae el `device_ref`
  nuevo o `null`.
- Si la membresía del viewer terminó o venció, o el viewer es de otra marca, no
  recibe nada: la guardia de membresía responde `403` antes de calcular los campos.
  Y en su propio team, un usuario de otra marca nunca recibe referencias ajenas.
- **Nunca** se exponen el `device_id` (IMEI), `organization_id` ni `account_id`.
  `unit_ref` y `device_ref` son UUID opacos y estables: solo sirven junto con un
  data token que los conceda, así que conocerlos no da acceso a nada.
- El cálculo es solo lectura: no hace commit ni escribe en Kafka o Valkey.

Formato de token: no se agrega ninguno. La API REST sigue autenticada con Cognito y
el data token sigue siendo un `scope_ref` opaco con el alcance en Valkey, que permite
revocar al instante. Se descartaron JWT y PASETO con el alcance dentro (no se pueden
revocar antes de que venzan) y Biscuit (su verificación offline rompe la revocación
inmediata y añade una dependencia).

**Nota para clientes (iOS / Android).** El digest con que la app sondea los shares
debe incluir `device_ref`. Si cambia (GPS reasignado) o pasa a `null`, la app pide un
data token nuevo y quita la unidad del mapa. Los campos son opcionales: un cliente
viejo los ignora.

> Deuda conocida (fuera de esta historia): `unit_id` interno ya se expone a todos los
> miembros del team.

### GET /api/v1/teams/{team_id}/shareable-units

Unidades que el usuario autenticado puede compartir **hoy** en este team. El selector
de vehículos de las apps ofrece **solo** esta lista: reemplaza al cálculo local con
`isMaster`, para que la app no ofrezca algo que el POST rechace con `403` ni esconda
algo que el POST aceptaría. Cada elemento cumple la
[regla `can_share_unit`](#regla-can_share_unit).

Permiso: miembro vigente del team (membresía sin `ended_at` y `expires_at` no
alcanzado), desde la cuenta del team.

Respuesta `200` (`DataResponse`, sin `meta` ni paginación):

```json
{
  "data": [
    { "unit_id": "uuid", "name": "Camión 01", "plate": "ABC-123-D" },
    { "unit_id": "uuid", "name": "Camión 02", "plate": null }
  ]
}
```

| Campo | Tipo | Notas |
| ----- | ---- | ----- |
| `unit_id` | uuid | id de la unidad; es el `unit_id` que se manda al POST |
| `name` | string | nombre de la unidad |
| `plate` | string \| null | placa del `vehicle_profile`; `null` si la unidad no tiene `vehicle_profile` o no tiene placa |

Reglas del listado:

- **Orden estable** por `name` y, a igual nombre, por `unit_id`.
- **No expone** `organization_id` ni ningún otro id de organización o de cuenta: la
  respuesta solo trae los tres campos de la tabla.
- **Excluye** las unidades con `deleted_at` y las que ya tienen un share vivo
  (`active` o `paused`, es decir, no `revoked`) de `source_type: vehicle` en este
  team. Una unidad cuyo share se revocó vuelve a aparecer.
- Solo incluye unidades de organizaciones de la cuenta (marca) del team donde el
  usuario es `owner`; nunca unidades de otra marca.
- **Lista vacía = `200`** con `{"data": []}`, nunca `404`.

Errores:

| Código | Cuándo |
| ------ | ------ |
| `404` | El team no existe, es de otra marca (cuenta), el usuario no es miembro, o su membresía terminó o venció |

Los cuatro casos del `404` dan **la misma respuesta**, para que el endpoint no sirva
para enumerar teams ajenos. A diferencia del resto de operaciones de miembro
(`403 MEMBERSHIP_EXPIRED`), aquí una membresía vencida también es `404`.

### GET /api/v1/teams/{team_id}/shares

Permiso: cualquier miembro vigente, desde la cuenta del team. Muestra solo shares de miembros vigentes (`active_member_filter()`). Filtros: `member_id`, `status`.

Un share pasa a `revoked` también cuando quien comparte pierde el derecho sobre la
unidad: la unidad se borra (`deleted_at`) o se reasigna a otra organización, o
quien comparte deja de ser `owner` con membresía `ACTIVE` en ella (NEXUS-S3-05b3).
El cambio se hace en la misma transacción que lo provoca y es terminal: el share no
revive si después recupera el derecho, y hay que crear uno nuevo. El contrato de la
respuesta no cambia; no hay un campo con el motivo.

```json
{
  "data": [
    {
      "id": "uuid",
      "source_type": "vehicle",
      "status": "active",
      "expires_at": "2027-01-01T00:00:00Z",
      "membership_expires_at": "2026-12-01T00:00:00Z",
      "effective_expires_at": "2026-12-01T00:00:00Z",
      "remaining_seconds": 1296000,
      "is_effective": true,
      "unit_ref": "uuid",
      "device_ref": "uuid",
      "unit_name": "Camión 01",
      "plate": "ABC-123-D"
    },
    {
      "id": "uuid",
      "source_type": "vehicle",
      "status": "paused",
      "expires_at": null,
      "membership_expires_at": null,
      "effective_expires_at": null,
      "remaining_seconds": null,
      "is_effective": false,
      "unit_ref": null,
      "device_ref": null,
      "unit_name": null,
      "plate": null
    }
  ]
}
```

El segundo share está pausado: se lista con su estado y vigencia, pero sin
[referencias de la unidad](#referencias-de-la-unidad-compartida-nexus-s3-blk-01).
Ejemplos abreviados: la respuesta trae además `team_id`, `member_id`, `user_id`,
`unit_id`, `created_at` y `updated_at`.

### POST /api/v1/teams/{team_id}/members/{member_id}/shares

Solo el propio miembro (`403 SHARE_REQUIRES_SELF`), con membresía vigente
(`403 MEMBERSHIP_EXPIRED`). Team `ACTIVE` y no vencido (`400 TEAM_EXPIRED`).

```json
{ "source_type": "vehicle", "unit_id": "uuid", "expires_at": "2027-01-01T00:00:00Z" }
```

- `vehicle`: se aplica la [regla `can_share_unit`](#regla-can_share_unit). Quien
  comparte debe ser `owner` de la organización dueña de la unidad; tener la unidad
  asignada no basta. Toda unidad que lista `GET /shareable-units` da `201` aquí.
- Un mismo vehículo (o un `none`) no revocado solo una vez por miembro (`409
  SHARE_ALREADY_EXISTS`).

Respuesta `201` (`DataResponse`): el share creado. Los cuatro campos de
[referencias de la unidad](#referencias-de-la-unidad-compartida-nexus-s3-blk-01) se
calculan después de confirmar el share y para quien lo crea; si la unidad está en su
alcance, vienen llenos:

```json
{
  "data": {
    "id": "uuid",
    "source_type": "vehicle",
    "unit_id": "uuid",
    "status": "active",
    "expires_at": "2027-01-01T00:00:00Z",
    "membership_expires_at": null,
    "effective_expires_at": "2027-01-01T00:00:00Z",
    "remaining_seconds": 518400,
    "is_effective": true,
    "unit_ref": "uuid",
    "device_ref": "uuid",
    "unit_name": "Camión 01",
    "plate": "ABC-123-D"
  }
}
```

Errores de la unidad (`source_type: vehicle`):

| Código | `detail` | Cuándo |
| ------ | -------- | ------ |
| `404` | `Unidad no encontrada` | La unidad no existe, está borrada (`deleted_at`) o es de otra marca (cuenta). Misma respuesta en los tres casos |
| `403` | `VEHICLE_SHARE_REQUIRES_ORG_OWNER` | La unidad es de la marca del team, pero el usuario no es `owner` (membresía `ACTIVE`) de su organización |

### PATCH /api/v1/teams/{team_id}/shares/{share_id}

```json
{ "status": "paused", "expires_at": "2027-01-01T00:00:00Z", "clear_expires_at": false }
```

- Quien comparte: cualquier cambio. Reactivar (`active`) un vehículo repite la
  verificación de dueño.
- `OWNER`/`ADMIN` del team: solo `paused` o `revoked`, sin tocar la vigencia
  (`403 SHARE_MODERATION_ONLY`).
- Sobre un share `revoked`: `409 SHARE_REVOKED`. Para compartir otra unidad, revocar y
  crear uno nuevo.

Respuesta `200` (`DataResponse`): el share actualizado, con las
[referencias de la unidad](#referencias-de-la-unidad-compartida-nexus-s3-blk-01)
calculadas para quien hace el `PATCH` después de confirmar el cambio. Si el `PATCH`
pausa o revoca, el share deja de estar vigente y los cuatro campos vienen en `null`:

```json
{
  "data": {
    "id": "uuid",
    "source_type": "vehicle",
    "unit_id": "uuid",
    "status": "paused",
    "expires_at": "2027-01-01T00:00:00Z",
    "membership_expires_at": null,
    "effective_expires_at": "2027-01-01T00:00:00Z",
    "remaining_seconds": 518400,
    "is_effective": false,
    "unit_ref": null,
    "device_ref": null,
    "unit_name": null,
    "plate": null
  }
}
```

Al reactivarlo (`"status": "active"`), los cuatro campos vuelven a llenarse si la
unidad está en el alcance de quien hace la petición.

## Visibility Rules

### GET /api/v1/teams/{team_id}/visibility-rules

Permiso: miembro del team.

### POST /api/v1/teams/{team_id}/visibility-rules

Permiso: `OWNER` o `ADMIN`.

Request:

```json
{
  "subject_role": "EMPLOYEE",
  "viewer_role": "ADMIN",
  "access_mode": "SCHEDULED",
  "schedule": {
    "timezone": "America/Mexico_City",
    "windows": [
      {
        "days": ["MON", "TUE", "WED", "THU", "FRI"],
        "start": "08:00",
        "end": "18:00"
      }
    ]
  },
  "is_active": true,
  "metadata": {}
}
```

Reglas de schedule:

- Si `access_mode = SCHEDULED`, `schedule` es obligatorio.
- `timezone` valida IANA.
- `windows` no vacio.
- `days` en `MON..SUN`.
- `start` y `end` con formato `HH:mm`.

### PATCH /api/v1/teams/{team_id}/visibility-rules/{rule_id}

Permiso: `OWNER` o `ADMIN`.

### POST /api/v1/teams/{team_id}/visibility-rules/{rule_id}/activate

Permiso: `OWNER` o `ADMIN`.

### POST /api/v1/teams/{team_id}/visibility-rules/{rule_id}/deactivate

Permiso: `OWNER` o `ADMIN`.

### DELETE /api/v1/teams/{team_id}/visibility-rules/{rule_id}

Permiso: `OWNER` o `ADMIN`.

## Invites

### POST /api/v1/teams/{team_id}/invites

Permiso: `OWNER` o `ADMIN`.

Request:

```json
{
  "invite_method": "LINK",
  "invited_role": "MEMBER",
  "expires_at": "2027-01-01T00:00:00Z",
  "max_uses": 1,
  "membership_expires_at": "2027-06-01T00:00:00Z",
  "metadata": {}
}
```

Reglas:

- Team debe estar `ACTIVE`.
- `ADMIN` no puede invitar como `OWNER`.
- `expires_at` debe ser futura: es la vigencia del **token**.
- `membership_expires_at` (opcional, futura) es la vigencia de la **membresía** que
  concede; se copia a `members.expires_at` al aceptar. Relojes independientes.

Response incluye `token` (solo una vez) e `invite_url`.

`invite_url` se construye en `_build_invite_url` (`app/services/team_invite_service.py`) como
`{INVITE_BASE_URL.rstrip("/")}/invite/{token}`, donde `INVITE_BASE_URL` es un ajuste
obligatorio de `app/core/config.py` (validado al arrancar como URL absoluta `http(s)` con
host; en producción `https://nexus.geminislabs.com`). Debe apuntar al dominio que sirve el
`apple-app-site-association` / `assetlinks.json` del entorno correspondiente, para que el link
abra la app en dev y staging y no solo en producción.

> **El token solo se devuelve en esta respuesta.** En BD se guarda únicamente su SHA-256,
> así que el link es irrecuperable por diseño: `GET /invites` no puede reconstruirlo.
> Los clientes deben compartirlo en el momento de crearlo; para volver a invitar, se crea
> una invitación nueva.

### GET /api/v1/teams/{team_id}/invites

Permiso: `OWNER` o `ADMIN`.

No retorna `token_hash`.

### POST /api/v1/teams/{team_id}/invites/{invite_id}/revoke

Permiso: `OWNER` o `ADMIN`.

Marca `is_active = false`.

### GET /api/v1/invites/{token}

Publico. Valida vigencia por:

- `is_active = true`
- `expires_at > now`
- `used_count < max_uses`
- team `ACTIVE`

### POST /api/v1/invites/{token}/accept

Requiere JWT.

Flujo en una sola transacción:

1. Valida token hash y vigencia (`409 INVITE_ALREADY_USED` si ya agotó usos).
2. Valida team `ACTIVE`.
3. Valida que el usuario sea de la misma cuenta que el team (`B19`); si no,
   `403 TENANT_MISMATCH` sin consumir la invitación.
4. Busca membresía no terminada (`not_ended_filter()`):
   - Si existe y está vigente: `409 ALREADY_MEMBER` idempotente sin incrementar
     `used_count`.
   - Si existe y está vencida: la termina con `ended_reason = "membership_expired"`
     (revocando sus shares) antes de insertar la fila nueva, todo en la misma
     transacción.
5. Inserta la nueva membresía con `invited_role`.
6. Incrementa `used_count` y, si alcanza `max_uses`, desactiva la invitación.
7. Si ocurre un `IntegrityError` concurrente sobre el índice único parcial
   `uq_team_members_active`, revierte la transacción y responde
   `409 MEMBERSHIP_CONFLICT`.

## Emergency Events

### POST /api/v1/teams/{team_id}/emergency-events

Permiso: miembro del team con rol habilitado (`OWNER`, `ADMIN`, `MEMBER`, `DEPENDENT`, `EMPLOYEE`, `EMERGENCY_CONTACT`).

Request:

```json
{
  "emergency_type": "SOS",
  "metadata": {
    "message": "Necesito ayuda"
  }
}
```

Regla: evita multiples eventos `ACTIVE` del mismo usuario dentro del mismo team.

### GET /api/v1/teams/{team_id}/emergency-events

Permiso: miembro del team.

Query params:

- `status` (opcional)
- `page` (default `1`)
- `page_size` (default `50`, max `100`)

### POST /api/v1/teams/{team_id}/emergency-events/{event_id}/resolve

Permiso: actor del evento, `OWNER` o `ADMIN`.

### POST /api/v1/teams/{team_id}/emergency-events/{event_id}/cancel

Permiso: actor del evento, `OWNER` o `ADMIN`.

## Internal Snapshot

### GET /api/v1/internal/teams/snapshot

Query params opcionales:

- `updated_after` (datetime)
- `account_id` (uuid)

### GET /api/v1/internal/teams/{team_id}/snapshot

Retorna snapshot de team, miembros vigentes (`active_member_filter()`), reglas y eventos activos.

## Eventos Kafka

Operaciones mutantes publican en `team-rules-updates` con `team_id` como key.

Eventos emitidos por la implementacion actual:

- `TEAM_CREATED`
- `TEAM_UPDATED`
- `TEAM_SUSPENDED`
- `TEAM_ACTIVATED`
- `TEAM_EXPIRED`
- `TEAM_DELETED`
- `TEAM_MEMBER_JOINED` (al aceptar una invitación; ya no hay alta directa)
- `TEAM_MEMBER_UPDATED`
- `TEAM_MEMBER_REMOVED`
- `VISIBILITY_RULE_CREATED`
- `VISIBILITY_RULE_UPDATED`
- `VISIBILITY_RULE_ACTIVATED`
- `VISIBILITY_RULE_DEACTIVATED`
- `VISIBILITY_RULE_DELETED`
- `TEAM_INVITE_CREATED`
- `TEAM_INVITE_REVOKED`
- `TEAM_INVITE_ACCEPTED`
- `TEAM_SHARE_CREATED`
- `TEAM_SHARE_UPDATED`
- `EMERGENCY_STARTED`
- `EMERGENCY_RESOLVED`
- `EMERGENCY_CANCELLED`
