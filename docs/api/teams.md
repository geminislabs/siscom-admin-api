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

### POST /api/v1/teams/{team_id}/suspend

Permiso: `OWNER` o `ADMIN`.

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

### POST /api/v1/teams/{team_id}/expire

Permiso: `OWNER` o `ADMIN`.

Regla: solo expira si status es `ACTIVE` y `expires_at <= now`.

### DELETE /api/v1/teams/{team_id}

Permiso: `OWNER`.

Realiza eliminacion logica (`status = DELETED`).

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
      "is_effective": true
    }
  ]
}
```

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
