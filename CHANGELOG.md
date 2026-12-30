# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.70.1] - 2026-12-29

**Sin migraciones.** La cabeza sigue en `051_data_token_scope_refs`.

**Rollback.** Redesplegar `v1.70.0`. No toca el esquema.

### Fixed

- `/commands` acepta solo token de servicio con rol `GAC_ADMIN`; las apps siguen usando
  `/user-commands`. Al crear un comando se rechazan las claves de `command_metadata` que asigna el
  servidor.
- La sincronización de comandos (`/commands` y `/user-commands`) valida la URL de destino y no
  sigue redirecciones.

## [1.70.0] - 2026-12-28

**Con migraciones.** La cabeza pasa de `047_politica_de_versiones` a `051_data_token_scope_refs`.
Se aplican en este orden (la cadena es así a propósito): `048_team_shares_y_vigencias`,
`050_revocation_outbox`, `049_membresias_terminadas` y `051_data_token_scope_refs`. Todas son
aditivas salvo una cosa: la `049` **quita la restricción** `uq_team_member` (UNIQUE
`(team_id, user_id)`) y la sustituye por el índice parcial `uq_team_members_active`.

**Rollback.**

1. **Casi siempre basta revertir la imagen** (`v1.69.0`). El código anterior convive con el esquema
   nuevo. El deploy ya revierte la imagen solo si el contenedor no levanta. Una salvedad: `v1.69.0`
   no conoce `ended_at`, así que mientras corra, las membresías terminadas con `v1.70.0` le
   aparecen como vigentes.
2. **Solo si hace falta revertir también el esquema**, y **antes** de desplegar el tag anterior:
   `alembic downgrade 047_politica_de_versiones`. Borra `team.team_shares`,
   `public.revocation_outbox`, `public.data_token_scope_refs` y las columnas nuevas de
   `team.members` / `team.invites`. El downgrade de la `049` es **condicional**: aborta si ya hay
   membresías terminadas o pares `(team_id, user_id)` repetidos, porque recrear `uq_team_member`
   las volvería vigentes o fallaría. Pasado ese punto, la respuesta es restaurar respaldo.

### Removed

- `POST /api/v1/teams/{team_id}/members` (NEXUS-S2-01). Ahora responde `405`. Quitarlo rompe el
  contrato: quien lo usaba debe pasar a `POST /teams/{id}/invites` y luego a
  `POST /team-invites/{token}/accept`. La invitación queda como la única forma de entrar a un team.
  También se retiran `TeamService.add_member`, el schema `TeamMemberCreate` y el evento
  `TEAM_MEMBER_ADDED`. Desde ahora toda alta emite `TEAM_MEMBER_JOINED`.

### Security

- `filelock` 4.2.10 → 4.3.0 (30 avisos de pip-audit, entre ellos `CVE-2026-144405`).
- Riesgo aceptado: `Pillow` 13.0.0 (`CVE-2026-137940`), sin versión corregida y sin uso de
  `ImageMath` en este servicio. Ver «Riesgos aceptados» en `docs/security/threat-model.md`.
- Aislamiento de tenant en Teams (NEXUS-S2-01). `TeamService.require_same_account` compara la
  cuenta de la organización activa del usuario con `team.account_id` y responde
  `403 TENANT_MISMATCH` si no coinciden. Se aplica a:
  - aceptar una invitación (no la consume);
  - crear una invitación;
  - todas las operaciones OWNER/ADMIN, que pasan por `require_role_in_tenant`: estado del team,
    invitaciones, roles y reglas de visibilidad;
  - eliminar el team.

  A un miembro de otra cuenta que ya existía antes del cambio no se le pueden dar permisos
  (`PATCH` responde `403`); solo se le puede remover.

### Added

- Fuentes compartidas por miembro (NEXUS-S2-02): `GET /teams/{id}/shares`,
  `POST /teams/{id}/members/{member_id}/shares` y `PATCH /teams/{id}/shares/{share_id}`, sobre la
  tabla `team.team_shares`. Un share puede ser `vehicle` o `none`, pasa por los estados
  `active`, `paused` y `revoked` (este último es terminal) y tiene su propia vigencia.
- Vigencia de la membresía: `invites.membership_expires_at` se copia a `members.expires_at` al
  aceptar, y luego se ajusta con `PATCH /members/{id}` (`expires_at` / `clear_expires_at`).
- Reloj de tres niveles en shares (NEXUS-S3-02): la vigencia efectiva es la menor entre
  `teams.expires_at`, `members.expires_at` y `team_shares.expires_at` (`NULL` = sin límite;
  `now >= expires_at` = vencido). `GET /teams/{id}/shares` agrega `remaining_seconds`
  (`null` sin límite, `0` vencido). Una membresía vencida cuenta como no-miembro
  (`403 MEMBERSHIP_EXPIRED`) y compartir en un team vencido responde `400 TEAM_EXPIRED`,
  aunque el team siga en `ACTIVE`.
- Unidades compartidas en el alcance del data token (NEXUS-S3-04): al emitir, el scope
  (`dt:scope:<ref>:{dev,unit}`) incluye las unidades que **otros** miembros comparten hoy
  con el usuario por sus teams, con `"access": "shared"` y como ventana `[desde, vence)`
  (`desde` = el más tardío entre la creación del share y la entrada del viewer al team;
  `vence` = la vigencia efectiva del reloj de tres niveles, evaluada en el instante de la
  firma). Lo propio gana siempre: una unidad que el usuario ya ve conserva `access: full`
  y su ventana. Lo que no es compartido se escribe byte a byte igual que antes (`access`
  ausente equivale a `full`). Sin migración.
- Regla única de «quién puede compartir» (NEXUS-S3-05e): `GET /teams/{id}/shareable-units` y
  `can_share_unit`. Solo comparte el OWNER de la organización dueña del vehículo, dentro de la
  cuenta del team.
- Revocación inmediata de lo compartido (NEXUS-S3-05a, 05b2, 05b3, 05f): pausar, revocar o acortar
  un share, terminar una membresía, suspender o vencer un team, y perder el derecho sobre el
  vehículo (baja, cambio de organización, dejar de ser OWNER) escriben la marca
  `dt:scope:<ref>:revoked` en Valkey. Pasa por un outbox transaccional
  (`public.revocation_outbox`, migración `050`) que se vacía tras el commit y al arrancar.
- Las membresías se terminan, no se borran (NEXUS-S3-05b1, migración `049`): `ended_at` y
  `ended_reason` en `team.members`, para poder responder quién pudo ver qué y cuándo. Borrar
  físicamente una unidad con shares falla (`ON DELETE RESTRICT`); las unidades se dan de baja con
  `deleted_at`. Suspender un team es solo del OWNER y deja únicamente a los propietarios.
- `public.data_token_scope_refs` (migración `051`): la emisión del data token registra cada
  `scope_ref` en Postgres, para que una revocación pendiente no se pierda si Valkey se reinicia.
- Los shares de vehículo traen `unit_ref`, `device_ref`, `unit_name` y `plate`
  (NEXUS-S3-BLK-01), solo para lo que el data token del usuario ya alcanza.
- Stack local con data token exigido y guion E2E del corte (HTTP 401 y WS 1008, también con
  Valkey caído) en `local-stack/` (NEXUS-S3-01, S3-05c).
- Trazabilidad del aviso de privacidad de Teams contra el código en
  `docs/legal/teams-aviso-trazabilidad.md` (NEXUS-S3-10).

### Fixed

- `POST /teams/{id}/expire` y `/activate` respondían 500 con `expires_at` definido: comparaban
  un `timestamptz` contra `utcnow()` naive.
- Reasignar el GPS de una unidad compartida no cortaba el acceso de quien la recibía
  (NEXUS-S3-BLK-02). Ahora revoca en el mismo commit.

## [1.69.0] - 2026-11-14

**Sin migraciones.** La cabeza sigue en `047_politica_de_versiones`.

**Rollback.** Redesplegar `v1.68.0`; no toca el esquema. Lo único que se pierde es
`POST /internal/data-token`: si gac-web ya está desplegado con el mapa que lo usa
(gac-web#41), ese mapa se queda sin datos hasta volver a liberar esta versión.

### Added

- `POST /api/v1/internal/data-token`: el data token del mapa de dispositivos de GAC. GAC lee de
  siscom-api por IMEI y sin credencial, así que al encender `DATA_TOKEN_ENFORCED` su mapa se
  quedaría sin datos. Recibe IMEIs (de 1 a 50) y devuelve el token y el `device_ref` de cada uno.
  El alcance son solo esos dispositivos, con ventana completa y la misma vida que una sesión de
  Nexus. Queda en un índice de revocación propio (`gac`) y deja el log
  `internal.data_token.emitido`. Ver `docs/api/internal-data-token.md`.

### Changed

- Dependencias en parche/minor (reemplaza a #194 de Dependabot): FastAPI 0.162, Starlette 1.10,
  SQLAlchemy 2.1.8, pydantic 2.14.3, boto3/botocore 1.43.125, sentry-sdk 2.74, pytest 9.2 y 25 más.
  El grupo subía `opentelemetry-api`/`sdk`/`exporter` a 1.45.2 pero dejaba las
  `opentelemetry-instrumentation-*` en 0.66b1, que fijan `semantic-conventions==0.66b1` contra el
  `==0.66b2` del SDK: `pip` no resolvía. Las cinco instrumentaciones suben a 0.66b2.
- Segundo grupo de parches (#198): FastAPI 0.162.4, boto3/botocore 1.44.0, typer 0.29,
  fastapi-cloud-cli 0.27.1, click 8.5.1, markdown-it-py 4.3, filelock 4.2.10 y annotated-doc 0.0.6.
- websockets 17.4 (#167). Es transitiva: el código no la importa.

## [1.68.0] - 2026-11-10

**Sin migraciones.** La cabeza sigue en `047_politica_de_versiones`.

**Rollback.** Redesplegar `v1.67.0`; no toca el esquema. Lo suspendido con este tag sigue
suspendido después del rollback (es `status` en `accounts`/`organizations`), pero vuelve el 403
genérico y el pago deja de reactivar. Comprobado el 10/11: en producción no había ninguna cuenta ni
organización `SUSPENDED` o `DELETED` antes de liberar.

### Added

- Suspensión de cuentas y organizaciones: una organización suspendida o borrada —ella o su cuenta— cierra el acceso a sus datos con un 403 propio (`error_code` `organization_suspended`/`organization_deleted`, `suspended_by`, `can_manage_billing`) en vez del genérico. Siguen abiertos el perfil, la sesión, `/auth/me` y `/auth/organizations` (con `access_blocked` en cada fila), el registro del teléfono para push y, para owner y billing, la facturación. GAC suspende con `PATCH /internal/accounts/{id}/status`, que puede arrastrar a las subcuentas de una marca, y al suspender revoca las sesiones. El login funciona y devuelve `data_token: null`. Contrato en `docs/api/suspension.md` (#195)
- Reactivar al pagar: un pago exitoso levanta la suspensión por falta de pago de la cuenta (y de las subcuentas que su marca arrastró) y de la organización, en la misma transacción del pago, con su `account_events` (`actor_type = system`, `reason = payment`). GAC dice la causa al suspender: `cause` en `PATCH /internal/accounts/{id}/status` y en `PATCH /internal/organizations/{id}/status`, `non_payment` por defecto u `other`, que sólo se levanta desde GAC. El cambio de estado de una organización ahora se audita (`org_status_changed`). Contrato en `docs/api/suspension.md#reactivar-al-pagar`

### Fixed

- Mover un equipo de unidad apaga los enlaces compartidos de la unidad que lo pierde. Antes solo se apagaban al desasignarlo; al reasignarlo, devolverlo o reemplazarlo seguían vivos hasta caducar y mostraban un equipo que ya era de otra unidad, o de otra organización. De paso, reasignar un equipo a una unidad donde ya estuvo daba 500 (#193)
- El detalle de un viaje en curso devolvía 500 (#192)

## [1.67.0] - 2026-11-07

**Sin migraciones.** La cabeza sigue en `047_politica_de_versiones`.

**Rollback.** Redesplegar `v1.66.0`; no toca el esquema. Lo que se haya guardado desde GAC se queda
en la tabla y lo sigue aplicando `client-config`.

### Added

- `/api/v1/client-version-policy`: GAC administra la política de versiones de las apps móviles (§3.3), solo con su PASETO. `GET` devuelve las dos filas. `PUT /{platform}` reemplaza la fila entera, la firma como `updated_by = gac:<internal_id>` y deja `client_version_policy.actualizada` con antes y después. `GET /{platform}/installs?days=30` da las instalaciones activas por versión desde `mobility.devices` (solo conteos). `POST /{platform}/preview` calcula el impacto sin guardar, con la misma regla que `client-config`. Los 422 llevan siempre `{detail, field}`, también los de validación. No se puede obligar a actualizar (mínimo o versiones bloqueadas) sin `store_url`. Guardar vacía la caché del middleware 426 de ese worker; los demás tardan hasta 60 s. El runbook `politica-de-versiones.md` pasa a ser solo el respaldo por SQL (#191)

## [1.66.0] - 2026-11-06

**Migraciones `046_historial_de_concesiones` y `047_politica_de_versiones`.** Cabeza:
`045_user_devices_locale` → `047_politica_de_versiones`. La `046` altera `public.user_units`
(de `pgadmin` en producción, comprobado el 06/11): añade `include_history` —las concesiones
existentes quedan en `true` y siguen viendo lo que veían—, crea `user_unit_grants_history` y un
trigger `AFTER DELETE` que la llena. La `047` crea `client_version_policy` con `ios` y `android`
sin mínimo ni aviso: al desplegar no se bloquea a nadie. Las dos tablas nuevas conceden
`SELECT`/`INSERT` (y `UPDATE` la política) al usuario de runtime de forma explícita.

**Rollback.** Basta revertir la imagen (`v1.65.1`): las migraciones son aditivas y la imagen
anterior ignora la columna y las tablas; el trigger sigue archivando, lo que no estorba. Solo si
hace falta revertir el esquema, antes de desplegar el tag viejo:
`alembic downgrade 045_user_devices_locale`, que borra `user_units.include_history`, el historial
de concesiones retiradas acumulado y la política de versiones.

### Added

- `GET /api/v1/client-config?platform=&version=&build=`: público; dice a la app móvil si su versión necesita actualización (`none` | `optional` | `required`) y adónde mandar (`store_url`). La política vive en `client_version_policy` y, hasta que GAC la administre, se cambia por SQL (`docs/runbooks/politica-de-versiones.md`) (#189)
- Las peticiones con `X-Client-Platform` y `X-Client-Version` de una versión por debajo del mínimo reciben `426` con `error_code: upgrade_required` y `store_url`; sin esas cabeceras (la web, las apps publicadas) no cambia nada. Si la política no se puede leer, deja pasar. Los logs de esas peticiones llevan `client_platform` y `client_version` (#190)
- `include_history` en las concesiones de unidades (`POST /user-units`, asignación y respuestas) (#188)

### Changed

- Una concesión de unidad nueva da acceso a lo ocurrido mientras estuvo vigente —alertas, viajes y data token—, salvo que se marque `include_history`. Retirarla la archiva en `user_unit_grants_history` y volver a concederla suma la ventana anterior. Los owners siguen viéndolo todo (#188)
- Los data tokens de sesión se revocan desde el ORM cuando una escritura estrecha el alcance (usuario desactivado, membresía pausada o retirada, owner degradado, unidad o dispositivo retirados), venga del endpoint que venga; emitir uno nuevo ya no revoca los anteriores, así que la web y el móvil pueden renovar a la vez (#186)
- Un usuario no `ACTIVE` recibe 403 aunque su token siga validando, y no puede renovar la sesión (#186)

### Removed

- `GET /api/v1/device-events` y los métodos sin uso `OrganizationService.add_member`, `update_member_role` y `remove_member` (#186, #187)

### Security

- `GET /api/v1/devices` y `GET /api/v1/devices/{id}` respondían sin autenticación, con IMEI, ICCID y notas; ahora exigen el token de servicio de GAC con rol `GAC_ADMIN`. Un test falla si aparece una ruta sin seguridad que no esté en la lista de públicas (#187)

## [1.65.1] - 2026-10-28

**Sin migraciones.** Requiere la variable `INVITE_BASE_URL` en el environment `test` (creada el 28/10
con `https://nexus.geminislabs.com`); sin ella el contenedor no arranca.

**Rollback.** Redesplegar `v1.65.0`.

### Fixed

- Los enlaces de invitación a equipos apuntan a `INVITE_BASE_URL` (obligatoria y validada al arrancar; en producción `https://nexus.geminislabs.com`); antes usaban `FRONTEND_URL` y daban 404

## [1.65.0] - 2026-10-28

**Migración `045_user_devices_locale`.** Cabeza: `044_vistas_del_plano_de_control` →
`045_user_devices_locale`. Añade `locale TEXT NOT NULL DEFAULT 'es'` a `public.user_devices` y
recrea `control_plane.user_devices` con esa columna. `user_devices` es de `pgadmin` en
producción (comprobado el 28/10), así que `siscom_migrator` puede alterarla.

**Rollback.** Basta revertir la imagen (`v1.64.1`): la migración es aditiva y la imagen anterior
ignora la columna. Solo si hace falta revertir el esquema, antes de desplegar el tag viejo:
`alembic downgrade 044_vistas_del_plano_de_control`, que borra `user_devices.locale`.

### Added

- Respuestas bilingües (`es` / `en`) según `Accept-Language`: el primer idioma de la cabecera decide, y cualquier cosa que no sea inglés cae en español. Los mensajes viven en `app/core/i18n.py`
- Correos de verificación, invitación y recuperación de contraseña en inglés (`app/templates/en/`). El idioma es el de quien hace la petición: en una invitación, el de quien invita
- `locale` (`es` | `en`) en `POST /user-devices` y en su respuesta, guardado en `user_devices.locale` y publicado en `control-plane-events` para que `alert-distributor` pueda enviar los push en el idioma del dispositivo

### Changed

- Los navegadores configurados en inglés reciben los errores de la API en inglés, porque mandan `Accept-Language: en` sin que el cliente lo pida

## [1.64.1] - 2026-10-27

**Sin migraciones.** Cabeza: `044_vistas_del_plano_de_control`, la misma de `v1.64.0`.

**Rollback.** Basta revertir la imagen (`v1.64.0`): no hay cambio de esquema. El usuario de
sistema de GAC, si ya se creó, se queda en `users` y no estorba a la versión anterior.

### Fixed

- `scripts/seed_gac_system_user.py` vuelve a funcionar: escribía `organization_id`, que desde la migración `036` es una propiedad sin setter, y el INSERT reventaba con `NotNullViolation`. Ahora exige `--organization-id` (la organización interna de Geminis, en vez de la más antigua), crea al usuario `INACTIVE` y busca el existente en la marca por defecto (#180)

### Security

- Pillow 13.0.0, filelock 4.2.4, certifi 2026.10.23 y setuptools 84.2.1: 47 avisos de `pip-audit` que tenían en rojo el job `security` desde el 26/10. Pillow solo la usa `fpdf2` para los recibos (#181)

## [1.64.0] - 2026-10-20

**Sin migraciones.** Cabeza: `044_vistas_del_plano_de_control`, la misma de `v1.63.0`.

**Rollback.** Basta revertir la imagen (`v1.63.0`): no hay cambio de esquema. Ningún cliente
manda todavía `X-Brand-Host` ni lee `brand`, así que revertir no afecta a nadie.

### Added

- Declaración explícita de marca para las apps nativas: cabecera `X-Brand-Host: <dominio>` en `/auth/login`, `/auth/register`, `/auth/forgot-password`, `/auth/reset-password` y `/auth/resend-verification`. Sólo cuenta si el `Host` no resuelve ya a una marca, pasa por la misma normalización y sólo resuelve dominios verificados; cualquier otra cosa cae en la marca por defecto, nunca en un error (§26 del documento de arquitectura, `docs/architecture/identidad-y-marca.md`)
- `brand` en la respuesta de `/auth/login` y `/auth/me` (`hostname`, `brand_name`, `is_default`): la marca con la que quedó la sesión, que es la que el cliente debe guardar
- `auth.login.success` registra `brand_source` (`host`, `header` o `default`)

### Security

- El preflight de CORS que pide `X-Brand-Host` se rechaza: los navegadores no pueden declarar marca y la web la sigue resolviendo por `Host`

## [1.63.0] - 2026-10-20

**Sin migraciones.** Cabeza: `044_vistas_del_plano_de_control`, la misma de `v1.62.1`.

**Rollback.** Basta revertir la imagen (`v1.62.1`): no hay cambio de esquema. Esa imagen
funciona con o sin `KAFKA_CONTROL_PLANE_SASL_*` en el entorno, así que el rollback no exige
volver a crear las variables.

### Changed

- `control-plane-events` publica con `KAFKA_SASL_*` y desaparecen `KAFKA_CONTROL_PLANE_SASL_USERNAME` y `KAFKA_CONTROL_PLANE_SASL_PASSWORD` (config, deploy, compose, `.env.example`). Existían para darle a este topic un usuario propio mientras el resto de admin-api producía con `alerts-rules-producer`; desde el 20/10 todo sale con `siscom-admin-api` y eran el mismo usuario dos veces
- `KAFKA_SASL_USERNAME` y `KAFKA_SASL_PASSWORD` ya no tienen valor por defecto en `config.py`: eran las credenciales de otro servicio (`events-alert-consumer`) escritas en el código. En producción el usuario de admin-api pasa a ser `siscom-admin-api` para todo lo que produce (ADR-008 §8); `.env.example` y la documentación lo reflejan

## [1.62.1] - 2026-10-20

**Sin migraciones.** Cabeza: `044_vistas_del_plano_de_control`, la misma de `v1.62.0`.

**Rollback.** Basta revertir la imagen (`v1.62.0`): no hay cambio de esquema. Con ella, quien
llega desde otra organización vuelve a no aparecer en `GET /users` ni a poder recibir unidades.

### Fixed

- **Pertenecer a una organización se decide por la membresía, no por `users.default_organization_id`.** Esa columna es la organización con la que nació el usuario; quien llegó desde otra organización (selector de cuenta) quedaba fuera en siete sitios: no aparecía en `GET /users`, y `POST /user-units` y `POST /units/{id}/users` respondían 404 al concederle una unidad, así que con la regla por membresía no podía ver nada ni había forma de arreglarlo desde Nexus. En GAC, los usuarios de una organización y los conteos por cuenta y por organización tampoco lo contaban. Ahora todos usan `access_control.es_miembro` (`organization_users`, `ACTIVE`; GAC lista también las pausadas). Los conteos de GAC pasan a ser personas con membresía activa, sin repetir a quien está en varias organizaciones de la misma cuenta
- `tests/test_pertenencia_por_membresia.py` falla si un endpoint o servicio vuelve a comparar `default_organization_id` o a leer `.is_master`, salvo en las excepciones declaradas con su razón. Encontró dos lecturas de `is_master` en `auth.py` que #174 no tocó: distinguen al usuario que se registró solo del invitado al verificar el correo, no autorizan, y quedan como excepción

### Deuda

- `users.default_organization_id` se sigue llamando como algo que decide pertenencia. Renombrarla (p. ej. `preferred_organization_id`) es una migración y toca todos sus usos; con el test de arriba el riesgo queda contenido y se deja para cuando se toque el modelo

## [1.62.0] - 2026-10-20

**Sin migraciones.** Cabeza: `044_vistas_del_plano_de_control`, la misma de `v1.61.0`.

**Rollback.** Basta revertir la imagen (`v1.61.0`): no hay cambio de esquema. Con ella vuelve el
hueco del maestro que actúa en otra organización, y `user_device` vuelve a emitirse en cada
apertura de la app.

### Fixed

- **Ver y gestionar una organización ya no depende de `users.is_master`, sino de ser `owner` con membresía activa de la organización en la que actúa la sesión** (`User.is_owner_of`, `User.is_active_organization_owner`). `is_master` es del usuario, no de la membresía: con el selector de cuenta, un maestro que actuaba en otra organización donde solo es `member` veía todas sus unidades (lista, detalle, alertas, viajes, telemetría y data token) y podía gestionarla (crear y editar unidades, invitar, conceder unidades, mandar comandos). Es la misma regla que aplica alert-distributor (ADR-008 §6). Para quien actúa en su organización por defecto no cambia nada: `owner` ≡ maestro, verificado en producción el 19/10. La columna `is_master` se sigue escribiendo, pero ya no se lee para autorizar

### Changed

- `control-plane-events` ya no emite `user_device` cuando lo único que cambió es `last_seen_at`/`updated_at`. iOS llama a `register` varias veces por cada apertura de la app, y cada llamada producía un evento idéntico (cuatro por apertura el 19/10). Sigue emitiendo el alta, la baja y cualquier cambio de dueño, token, plataforma, endpoint o `is_active`

## [1.61.0] - 2026-10-19

**Sin migraciones.** Cabeza: `044_vistas_del_plano_de_control`, la misma de `v1.60.0`.

**Rollback.** Basta revertir la imagen (`v1.60.0`): no hay cambio de esquema. Con ella vuelven
los dos problemas que esta versión corrige: la API no ve `KAFKA_CONTROL_PLANE_*` y vuelve a
publicar también en los topics viejos (si ya se borraron del clúster, esas publicaciones fallan y
quedan en el log, sin afectar a las respuestas).

### Fixed

- **`control-plane-events` no recibía nada.** `docker-compose.prod.yml` pasa al contenedor solo las variables que nombra en `environment:`, y `KAFKA_CONTROL_PLANE_TOPIC`, `_SASL_USERNAME` y `_SASL_PASSWORD` no estaban: el deploy las escribía en el `.env`, pero la API no las veía. Sin ellas, el topic tomaba su valor por defecto y la publicación caía al usuario de Kafka general, sin ACL sobre el topic: cada evento terminaba en `TopicAuthorizationFailedError` y `control_event_publish_failed`. Corrige además lo que decía la entrada de `1.60.0`: la emisión **no** estaba apagada por defecto, porque una variable ausente no es una variable vacía. Ahora el compose las pasa con `:-` (vacío = apagado) y `tests/test_variables_del_contenedor.py` falla si una variable del `.env` del deploy no llega al contenedor, o al revés

### Removed

- **Los topics de control viejos** (ADR-008, paso 5): ya no se publica en `user-devices-updates`, `unit-devices-updates` ni `user-units-updates`. `control-plane-events` es el único, y lo emite el ORM; ningún consumidor leía los viejos desde alert-distributor `v0.3.0` y event-processor `v1.3.0`. Se van `UserDevicesKafkaProducer`, `UnitDevicesKafkaProducer`, `UserUnitsKafkaProducer`, sus dependencias, los constructores de eventos viejos y las variables `KAFKA_USER_DEVICES_UPDATES_TOPIC`, `KAFKA_UNIT_DEVICES_UPDATES_TOPIC` y `KAFKA_USER_UNITS_UPDATES_TOPIC`

## [1.60.0] - 2026-10-19

**Migración.** `044_vistas_del_plano_de_control`. Cabeza: `043_defaults_de_id` →
`044_vistas_del_plano_de_control`. Crea el esquema `control_plane` con cinco vistas y da `USAGE`
y `SELECT` al `DB_USER` de runtime (`siscom`). No toca ninguna tabla. Antes de crear nada
comprueba que el migrador puede crear esquemas (`has_database_privilege`, medido `true` en
producción el 19/10).

**Emisión apagada.** Esta versión no publica en `control-plane-events` hasta que exista la
variable de GitHub `KAFKA_CONTROL_PLANE_TOPIC`; los topics viejos se escriben igual que antes.

**Rollback.**

1. **Casi siempre basta revertir la imagen** (`v1.59.1`) sin tocar la base: nada del código
   anterior lee las vistas. El despliegue ya revierte la imagen solo si el contenedor no levanta.
2. **Solo para desplegar un tag anterior**, y antes de hacerlo, porque el archivo de la migración
   vive en la imagen nueva:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 043_defaults_de_id
   ```

   Sin este paso, desplegar `v1.59.1` falla con
   `Can't locate revision identified by '044_vistas_del_plano_de_control'`.
   El downgrade borra el esquema `control_plane`: event-processor, si ya lee de ahí, deja de
   arrancar.

### Added

- `GET /tenant-config` acepta el parámetro `host`, que manda sobre la cabecera `Host` (Fase 4). Quien más lo consulta es el servidor de nexus-web, que llama con su propio `Host` —el de esta API—, y el balanceador enruta por esa cabecera, así que no hay otro modo de decirle por qué dominio entró el navegador. No abre nada: el Host nunca autoriza, el endpoint ya era enumerable y un dominio sin verificar sigue sirviendo la marca por defecto
- **Eventos del plano de control (ADR-008).** Migración `044_vistas_del_plano_de_control`: esquema `control_plane` con una vista por entidad (`users`, `organization_users`, `user_units`, `unit_devices`, `user_devices`), que es la foto de arranque de los consumidores y la fuente de cada evento. Un listener del ORM (`app/services/messaging/control_plane.py`) publica en `control-plane-events`, después de cada commit, el estado de toda clave tocada (`UPSERT`, o `DELETE` si la vista ya no la muestra), con reintentos; un evento que no sale deja `control_event_publish_failed`. Cubre por primera vez membresías (alta, rol, pausa, reactivación, baja) y el estado del usuario. Los topics viejos se siguen escribiendo igual. **Apagado por defecto**: se enciende con la variable `KAFKA_CONTROL_PLANE_TOPIC` cuando existan el topic, el usuario `siscom-admin-api` y sus ACL
- Los logs de `/auth/refresh` (`auth.refresh.success`, `.rejected` e `.identity_failed`) llevan `usuario` y `sesion`: los primeros 12 hex del SHA-256 del id del usuario y del refresh token presentado; el de éxito añade `rotado`. Hasta ahora no había con qué atribuir una renovación —el puerto del access log es el del balanceador, que reutiliza conexiones entre clientes—, así que dos refresh en el mismo segundo no se podían distinguir entre una carrera (la misma `sesion` dos veces) y dos sesiones que coinciden. Ni el token ni el id aparecen en claro

## [1.59.1] - 2026-10-13

**Sin migraciones.** Cabeza: `043_defaults_de_id`, la misma de `v1.59.0`.

**Rollback.** Basta revertir la imagen (`v1.59.0`): no hay cambio de esquema. Con ella, publicar y
descartar la marca vuelven a responder 500.

### Fixed

- **Publicar la marca y descartar el borrador ya no responden 500.** `tenant_branding.draft` era `Column(JSONB)` y asignarle `None` escribía el JSON `'null'`, no NULL de SQL; el `CHECK (draft IS NULL OR jsonb_typeof(draft) = 'object')` de la `027` lo rechazaba. La columna pasa a `JSONB(none_as_null=True)`. Sin migración. Los tests no lo veían porque `create_all()` no crea ese CHECK; `tests/test_borrador_nulo_esquema.py` lo prueba sobre el esquema migrado

## [1.59.0] - 2026-10-13

**Migración.** `043_defaults_de_id`. Cabeza: `042_marca_de_la_invitacion` → `043_defaults_de_id`.
Solo catálogo: `SET DEFAULT gen_random_uuid()` en `account_events.id` y
`organization_capabilities.id`, sin reescribir ni recorrer las tablas. Las dos son de `pgadmin`
(medido en producción el 13/10), que `siscom_migrator` ya alteró en la `033` y la `042`.

**Rollback.**

1. **Casi siempre basta revertir la imagen** (`v1.58.0`) sin tocar la base: el código anterior
   también cuenta con el default, así que conviene dejarlo puesto. El despliegue ya revierte la
   imagen solo si el contenedor no levanta.
2. **Solo para desplegar un tag anterior**, y antes de hacerlo, porque el archivo de la migración
   vive en la imagen nueva:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 042_marca_de_la_invitacion
   ```

   Sin este paso, desplegar `v1.58.0` falla con
   `Can't locate revision identified by '043_defaults_de_id'`.
   El downgrade quita los defaults y auditar vuelve a responder 500.

### Fixed

- **Auditar ya no responde 500** (migración `043_defaults_de_id`). En producción `account_events.id` era `uuid NOT NULL` sin DEFAULT y el modelo cuenta con `gen_random_uuid()`: cada inserción fallaba con `NotNullViolation`. Caían todos los endpoints que auditan —convertir una cuenta en marca y guardar sus capabilities desde GAC, publicar la marca, y alta, rol, estado y baja de miembros de una organización—, y la tabla nunca había guardado una fila. `organization_capabilities.id` tenía el mismo hueco (crear un override, cerrado con 403 desde la `041`). Los tests no lo veían porque su base sale de los modelos
- `scripts/verificar-deriva.py` compara también los defaults del servidor: una columna con `server_default` en el modelo tiene que tener DEFAULT en el esquema migrado desde el snapshot de producción. Encuentra exactamente estas dos columnas, y `tests/test_defaults_de_id_esquema.py` prueba con el `AuditService` real que antes de la `043` fallaba y después no

## [1.58.0] - 2026-10-13

**Sin migraciones.** Cabeza: `042_marca_de_la_invitacion`, la misma de `v1.57.0`.

**Rollback.** Basta revertir la imagen (`v1.57.0`): no hay cambio de esquema ni de datos. Con la
imagen anterior, `GET …/branding` y `POST …/publish` dejan de traer `adjustments` y la pantalla de
marca de nexus-web simplemente no muestra el aviso hasta guardar, como antes.

### Changed

- `GET /accounts/{id}/branding` y `POST …/branding/publish` devuelven también `adjustments`: los ajustes de contraste del tema que se edita (el borrador si lo hay; si no, lo publicado). Antes solo venían en la respuesta de `PUT …/draft`, así que la pantalla de marca los mostraba justo después de guardar y, al volver a entrar, el partner veía un color distinto del que eligió sin explicación. No se persisten: se recalculan desde las semillas con `marca_tema.derivar`, que es determinista. El campo pasa de `BrandingDraftOut` a `BrandingOut`
- Dependencias de Python al día (#158, 31 paquetes). Las cinco instrumentaciones de OpenTelemetry suben a 0.66b1 para ir a juego con el SDK 1.45.1; con 0.66b0 la resolución de dependencias fallaba

## [1.57.0] - 2026-10-13

**Migraciones.** `041_overrides_sin_autoservicio` (solo datos) y `042_marca_de_la_invitacion` (una
columna nullable con FK en `tokens_confirmacion`, sin relleno). Cabeza: `040_permisos_de_organizacion`
→ `042_marca_de_la_invitacion`. Medido en producción antes de liberar: `tokens_confirmacion` es de
`pgadmin` (el mismo dueño de las tablas que la `033` alteró sin problema) y hay **0** overrides en
`organization_capabilities`, así que la 041 no deja a nadie a medias.

**Rollback.**

1. **Para la 042 basta revertir la imagen** (`v1.56.0`): el código anterior no lee la columna.
2. **La 041 no se revierte con la imagen**, porque el código anterior también lee el catálogo. Para
   devolverle `capabilities.override` al owner, o para desplegar un tag anterior, antes de hacerlo:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 040_permisos_de_organizacion
   ```

   Sin este paso, desplegar `v1.56.0` falla con
   `Can't locate revision identified by '042_marca_de_la_invitacion'`. El downgrade borra la columna
   (pierde la marca de las invitaciones pendientes de otras marcas; hoy no hay ninguna) y le devuelve
   el permiso al owner.

### Security

- **Una membresía pausada ya no conserva su rol.** `OrganizationService.get_user_role` solo cuenta
  membresías `ACTIVE`. Antes, pausar la única membresía de alguien no le quitaba nada en los
  endpoints con permiso de organización, mientras el resto de la API ya la rechazaba
- **El owner de una organización ya no puede crear overrides de capabilities** de su propia
  organización (migración 041). El override manda sobre el plan, y quien se registra queda de owner:
  cualquiera podía subirse `max_devices` o `history_days` llamando a
  `POST /organizations/{id}/capabilities`. Las dos rutas de escritura responden 403 hasta que exista
  una interna para GAC; leerlas sigue abierto a los miembros. Los overrides existentes siguen
  vigentes hasta que venzan

### Fixed

- **Las invitaciones viven en la marca de quien invita** (§26, migración 042). Invitar, reenviar y
  aceptar —las tres consultas por correo que faltaban de acotar— buscan solo en esa marca, y
  `accept_invitation` crea al usuario en ella y con su proveedor de identidad. Antes lo creaba en la
  marca por defecto aunque el correo hubiera salido con la de quien invitó. Las invitaciones
  pendientes de hoy no traen marca y siguen en la marca por defecto, que es donde están todos los
  usuarios

## [1.56.0] - 2026-10-13

**Migración.** `040_permisos_de_organizacion`. Cabeza: `039_permiso_de_marca` →
`040_permisos_de_organizacion`. Solo datos: ocho permisos de alcance organización y sus filas en
`role_permissions`; no toca ninguna tabla existente. El despliegue la corre antes de levantar la
imagen nueva; sin ella, esa imagen responde 403 en los quince endpoints operativos (falla cerrado).

**Rollback.**

1. **Casi siempre basta revertir la imagen** (`v1.55.0`): el código anterior no lee esas filas. El
   despliegue ya revierte la imagen solo si el contenedor no levanta.
2. **Solo para desplegar un tag anterior**, y antes de hacerlo, porque el archivo de la migración
   vive en la imagen nueva:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 039_permiso_de_marca
   ```

   Sin este paso, desplegar `v1.55.0` falla con
   `Can't locate revision identified by '040_permisos_de_organizacion'`. El downgrade borra los ocho
   permisos y nada más; es seguro en cualquier momento.

### Changed

- **Los endpoints operativos preguntan por permiso, no por rol (D6 de B4).** `require_organization_role`
  y sus atajos (`require_owner`, `require_admin_or_owner`, `require_billing_access`) se reemplazan por
  `require_organization_permission`, que consulta el catálogo con el rol de la organización activa. Son
  quince endpoints de organizaciones, miembros, capabilities de organización, `PATCH /accounts/{id}` y
  suscripciones. **Nadie gana ni pierde acceso:** cada permiso lo reciben exactamente los roles que la
  jerarquía vieja dejaba pasar, y `tests/test_permisos_de_organizacion.py` lo compara endpoint por
  endpoint. El texto del 403 pasa de «Se requiere uno de los siguientes roles: …» a «Se requiere el
  permiso … en esta organización»
- La base de tests siembra los roles de organización y el catálogo de la 040 con el SQL de la propia
  migración

## [1.55.0] - 2026-10-12

**Migraciones.** `038_catalogo_de_permisos` y `039_permiso_de_marca`. Cabeza:
`037_por_defecto_activa` → `039_permiso_de_marca`. La 038 crea `permissions`, `roles` y
`role_permissions` y siembra los ocho roles de sistema; la 039 solo siembra datos (`branding.write`
para el owner y el admin de cuenta). Ninguna toca una tabla existente.

**Rollback.**

1. **Casi siempre basta revertir la imagen** (`v1.54.0`): las migraciones son aditivas y el código
   anterior ignora las tablas nuevas. El despliegue ya revierte la imagen solo si el contenedor no
   levanta.
2. **Solo si hace falta revertir también el esquema**, y antes de desplegar el tag viejo, porque el
   archivo de la migración vive en la imagen nueva:

   ```bash
   docker run --rm --network siscom-network --env-file .env \
     siscom-admin-api:latest alembic downgrade 037_por_defecto_activa
   ```

   Sin este paso, desplegar `v1.54.0` falla con
   `Can't locate revision identified by '039_permiso_de_marca'`. El downgrade **borra** el catálogo
   de permisos y los roles: es seguro poco después de liberar, y deja de serlo en cuanto haya
   borradores o publicaciones de marca (las auditorías en `account_events` no se borran).

### Added

- **Catálogo de permisos (B4, rebanada 1).** Tablas `permissions`, `roles` y `role_permissions` con
  los cuatro roles de sistema (owner, admin, billing, member) por alcance —cuenta y organización—,
  FK compuestas que impiden mezclar alcances y el catálogo vacío. `require_account_permission`
  autoriza contra la membresía real en `account_users` (403 cerrado), y un test de paridad exige que
  cada permiso que usa el código exista en la base y al revés. `GET /auth/me` suma `account_role`,
  `account_permissions` y `account_capabilities` (aditivo)
- **Endpoints de la pantalla de marca (B4, rebanada 2):** `GET /accounts/{id}/branding`,
  `PUT`/`DELETE .../branding/draft` y `POST .../branding/publish`, con `branding.write` y
  `white_label_enabled`. Contrato del tema `version: 1`: URLs `https://` con dominio, nunca
  descargadas; tokens derivados en el servidor en OKLCH con contraste AA **garantizado** (la semilla
  se ajusta al paso más cercano que cumple y se informa en `adjustments`). `brand_name` viaja en el
  borrador y `publish` lo copia a la columna, así que guardar no cambia lo que ven los usuarios. Cada
  escritura queda en `account_events`, y `publish` guarda lo publicado antes
- Endpoints internos para que GAC convierta una cuenta en marca (B4, rebanada 4), solo con el token PASETO de GAC: `PATCH /internal/accounts/{id}` (tipo `RESELLER` o `CUSTOMER`; la cuenta `PLATFORM` no cambia por API, y una cuenta con subcuentas vivas no regresa a cliente final), `GET /internal/accounts/{id}/capabilities` (valor propio y efectivo, con el ancestro que lo recorta) y `PUT`/`DELETE /internal/accounts/{id}/capabilities/{code}`, solo para las cuatro capabilities comerciales y con el tipo validado sin convertir. Cada escritura queda en `account_events` con `actor_type = service` y el usuario de GAC en `metadata`. Sin migración

### Fixed

- `POST /auth/refresh` responde **429** con `Retry-After: 30`, y no 500, cuando Cognito limita la renovación (`TooManyRequestsException`). Pasó en producción el 09/10/2026, con la rotación recién activada y varias pestañas de la web renovando a la vez. El refresh token sigue valiendo, así que no es un fallo del servidor. La nueva `ProveedorSaturado` hereda de `ErrorDelProveedor`, de modo que los demás endpoints siguen respondiendo como antes

## [1.54.0] - 2026-10-08

**Migraciones.** Ninguna. La cabeza sigue en `037_por_defecto_activa`.

**Rollback.** Redesplegar `v1.53.0` **mientras la rotación siga apagada en Cognito**: no toca el
esquema. Si ya se activó la rotación (y se quitó `ALLOW_REFRESH_TOKEN_AUTH`), primero volver a
permitir ese flujo y apagar la rotación, o el refresh deja de funcionar.

### Changed

- **`POST /auth/refresh` renueva con `GetTokensFromRefreshToken`** en vez de
  `InitiateAuth(REFRESH_TOKEN_AUTH)`. Es el prerrequisito para activar la rotación de refresh
  tokens: Cognito no deja habilitarla mientras el app client admita `ALLOW_REFRESH_TOKEN_AUTH`, y
  con ella activa rechaza ese flujo. Con la rotación apagada —la configuración actual— la respuesta
  es la misma, así que no cambia nada para los clientes. La API nueva recibe el secreto del cliente
  sin `SECRET_HASH` y no pasa por IAM. Un refresh token reusado tras el periodo de gracia
  (`RefreshTokenReuseException`) responde **401**, como uno vencido

### Fixed

- Un token sin `kid` en la cabecera daba **500** en vez de 401 en todo endpoint autenticado:
  `verify_cognito_token` leía `header["kid"]` fuera del `except`. Medido en producción el
  06/10/2026; ya pasaba con `python-jose`, no lo trajo PyJWT. No abría nada —el token se rechazaba
  igual—, pero era un error del servidor ante una credencial inválida. La función del refresco ya
  usaba `header.get("kid")`

## [1.53.0] - 2026-10-06

**Migraciones.** Ninguna. La cabeza sigue en `037_por_defecto_activa`.

**Rollback.** Redesplegar `v1.52.0`: no toca el esquema, así que no hay nada que revertir en la
base. Es el camino si tras el despliegue aparecen 401 en peticiones con un token válido.

### Security

- **`python-jose` se cambia por `PyJWT` (2.15.1).** Cierra las dos excepciones que había en los
  escáneres, las dos por `python-jose`: `CVE-2026-85394` (confusión de algoritmo con llave pública
  en DER) y `PYSEC-2026-1325` (`ecdsa`, Minerva). Ninguna era explotable aquí, pero eran permanentes
  por una sola llamada a la librería. Salen también `ecdsa`, `rsa` y `pyasn1`
  - `app/core/security.py`: `jwt.PyJWK(...).key` para la llave del JWK, `jwt.PyJWTError` en vez de
    `JWTError`. Misma verificación: firma RS256, `exp` (salvo en el refresco D2), `iss`,
    `token_use`, `client_id` y `sub`
  - **`verify_iat` desactivado a propósito**: PyJWT rechaza un `iat` en el futuro con margen cero, y
    `python-jose` sólo exigía que fuera entero (verificado en su código). Con el reloj del servidor
    un segundo por detrás del de Cognito, un token recién emitido se habría rechazado
  - `tests/test_pyjwt_paridad.py` fija lo que el cambio no podía mover: `iat` en el futuro, token
    malformado (401, no 500), JWK sin `alg`, `exp` vencido sigue rechazándose
  - Sin excepciones en `scripts/pip-audit-scan.sh` ni en `osv-scanner.toml`; `docs/security/threat-model.md`
    las pasa a «Cerrados»

## [1.52.0] - 2026-10-06

**Migraciones.** `037_por_defecto_activa`, solo datos: un `UPDATE` de `users.default_organization_id`
para quien ya la tuviera apuntando a una membresía no activa y le quede otra activa. Lo esperable
es que no toque ninguna fila. Cabeza: `036_organizacion_por_defecto` → `037_por_defecto_activa`.

**Rollback.** Redesplegar el tag anterior basta: el código de `v1.51.0` funciona igual con la
columna reparada. El `downgrade` de la `037` es un no-op deliberado (el valor anterior era el roto y
no se guarda), así que `alembic downgrade 036_organizacion_por_defecto` no borra nada; sólo hace
falta, antes de desplegar el tag viejo, para que alembic no aborte con
`Can't locate revision identified by '037_por_defecto_activa'`.

### Security

- **`CVE-2026-85394` en `python-jose` se registra como riesgo aceptado, con prueba.** Sin
  versión corregida; tumbaba el job `security` de cualquier PR. No es explotable aquí: los dos
  `jwt.decode` restringen a `RS256` y la llave llega como JWK. `tests/test_confusion_de_algoritmo.py`
  fabrica el token del ataque y exige 401. Registro en `docs/security/threat-model.md`; la salida
  de fondo sigue siendo cambiar `python-jose` por `PyJWT`

### Fixed

- **La organización por defecto ya no queda apuntando a una membresía inactiva.** Pausar
  (`PATCH /organizations/{org}/users/{id}/status`) o quitar (`DELETE`) la membresía por defecto de
  alguien dejaba `default_organization_id` colgando, y como toda petición sin `X-Organization-Id`
  se valida contra esa columna, la persona recibía 403 en todo —`/auth/organizations` incluido—
  aunque tuviera otras membresías activas. Ahora se sostiene un invariante: **si el usuario tiene
  alguna membresía ACTIVE, su organización por defecto es una de ellas**
  - `OrganizationService.reparar_organizacion_por_defecto` mueve la columna a la membresía activa
    más antigua (desempate por id de organización). Corre en la misma transacción en todo camino
    que cambia membresías: pausar, reactivar, `DELETE`, `POST /organizations/{org}/users`, crear
    organización y `OrganizationService.add_member`/`remove_member`. Sin otra activa, la columna se
    queda (es NOT NULL) y el 403 es correcto
  - Los clientes no cambian: sin organización elegida no mandan la cabecera, y el backend ya los
    resuelve a la nueva por defecto
  - El cambio queda en la auditoría: `default_organization_reassigned_to` en la metadata de
    `org_user_status_changed` y `org_user_removed` cuando la por defecto se movió
  - Revierte una decisión del 30/09 (`c7c278e`): entonces se dejó la columna colgando para «fallar
    cerrado en vez de adivinar cuál membresía es la nueva principal». Con el selector de cuenta en
    producción el criterio es fijo y la persona puede cambiarlo; la garantía de seguridad se
    conserva — la organización de la que se le sacó queda fuera, con y sin cabecera
- `GET /auth/organizations` autentica sólo la identidad (`get_current_user_identity`): no valida la
  organización por defecto ni lee `X-Organization-Id`. Es la salida cuando la organización en la
  que se actúa deja de ser válida. En el contrato OpenAPI desaparece el parámetro de cabecera (y
  su 422) de ese endpoint; un cliente que la mande no se rompe, se ignora

## [1.51.0] - 2026-10-04

**Migraciones.** Ninguna. La cabeza sigue en `036_organizacion_por_defecto`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir en
la base.

### Added

- `GET /auth/organizations` devuelve `is_default` en cada fila: si esa organización es la
  `default_organization_id` del usuario, la que usa cualquier petición sin `X-Organization-Id`.
  Sin el campo, los clientes del selector de cuenta (web, iOS, Android) tenían que adivinar cuál
  es «la de siempre» y marcaban la primera por orden alfabético, que no tiene por qué serlo. Se
  calcula contra la columna, no contra la organización activa: pedir la lista actuando en otra
  organización no lo mueve. Aditivo — ningún cliente existente se rompe por recibirlo

## [1.50.0] - 2026-10-03

**Migraciones.** Ninguna. La cabeza sigue en `036_organizacion_por_defecto`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir en
la base.

### Added

- **Plantillas de SES por marca (B4, §11 del documento de arquitectura).** Los tres correos
  transaccionales (`verification_email.html`, `invitation.html`, `password_reset.html`) ya no
  llevan "Geminis Labs" y su logo grabados a fuego fuera de cualquier variable — toman nombre,
  logo, enlace de acción y pie legal de la marca del destinatario
  - `app/services/tenancy.py` gana `resolver_dominio_publico_de_account`, inversa de
    `resolver_account_id_de_host`: de cuenta a su dominio primario verificado, para construir el
    enlace de acción de un correo (verificar correo, aceptar invitación) contra el dominio del
    partner cuando existe
  - `app/services/notifications.py` gana `BrandEmailContext` y `_resolver_contexto_de_marca`: dado
    un `brand_account_id` (el de `User.brand_account_id`, nunca el `Host` de la petición — en
    estos flujos el usuario ya está identificado), resuelve nombre, `logo_url`, `support_email` y
    `legal_url` desde `tenant_branding.published` y el dominio desde `tenant_domains`. Mismo patrón
    que `_proveedor_para_usuario` en `auth.py`
  - El remitente del correo pasa a `"{brand_name} <SES_FROM_EMAIL>"` con `Reply-To` opcional al
    correo de soporte de la marca — sin verificar un dominio SES por marca, mismo argumento que
    cerró la discusión de pools de Cognito por tenant en §5: aprovisionar N identidades por marca es
    el patrón de deriva que ya se rechazó ahí
  - **Cero migraciones**: reutiliza `tenant_branding.published` (JSONB, en producción desde
    `v1.28.0`) con tres claves nuevas (`logo_url`, `support_email`, `legal_url`), ya públicas de
    facto porque `GET /tenant-config` expone `published` completo sin autenticación
  - **Inerte por diseño, hoy**: sin `brand_account_id` resuelto, el correo sale igual que antes de
    B4 — mismo logo inline, mismo nombre, mismo pie. Cubierto por test en
    `tests/test_notifications_service.py`

## [1.49.0] - 2026-10-02

**Migraciones.** `036_organizacion_por_defecto` — renombra `users.organization_id` a
`default_organization_id`. Solo catálogo (`ALTER TABLE ... RENAME COLUMN`): sin reescritura de
tabla, sin bloqueo de lectores, sin downtime.

**Rollback.** Redesplegar el tag anterior. Si hiciera falta revertir el esquema,
`alembic downgrade 035_backfill_membresias` antes de desplegar el tag anterior — también solo
catálogo, igual de rápido.

### Added

- **Infraestructura del selector de cuenta (B3, §26 del documento de arquitectura).** Una misma
  credencial puede actuar en cualquiera de las organizaciones donde tenga membresía `ACTIVE`, no
  solo en la que la columna de la fila recordaba como «de origen»
  - `users.organization_id` se renombra a `default_organization_id` (migración `036`, solo
    catálogo — sin reescritura de tabla) y `organization_id` pasa a ser una propiedad de Python
    **sin setter**: devuelve la organización activa de la sesión si se pidió una, si no
    `default_organization_id`. Las ~64 lecturas de `current_user.organization_id` repartidas por
    `app/api/v1/endpoints/` no se tocan — siguen leyendo lo mismo, y es la propiedad la que decide
  - Nueva cabecera `X-Organization-Id`: `_load_current_user` (`app/api/deps.py`) la valida contra
    una membresía `ACTIVE` real en `organization_users` antes de aceptarla — el mismo candado que
    ya protegía la organización por defecto, ahora parametrizado. Pedir una organización ajena es
    403, nunca una fuga
  - `GET /auth/organizations` — las organizaciones donde el usuario autenticado tiene membresía
    activa, con su rol en cada una. Es el punto de entrada para que el cliente decida si tiene algo
    que mostrarle al usuario
  - **Inerte por diseño, hoy**: medido contra producción el 02/10/2026, cero usuarios con más de
    una membresía activa — sin cliente que mande la cabecera, el comportamiento no cambia para
    nadie. El selector de UI (nexus-web-page, móviles) queda para una rebanada aparte

## [1.48.1] - 2026-10-02

**Migraciones.** Ninguna.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir en
la base.

### Security

- **Cierra la rebanada de marca que B3 (`v1.48.0`) dejó anotada: `forgot-password`, `reset-password`
  y `resend-verification` ya resuelven marca por `Host`, igual que `/auth/login` y `/auth/register`.**
  Los tres buscaban `User` por correo a secas, ignorando `brand_account_id` — dos cuentas en marcas
  distintas con el mismo correo (el índice parcial de la `028` ya lo permite) podían enviarse
  mutuamente el código de recuperación o el token de verificación
  - **`reset-password` tenía un hueco más fino, y más grave.** El `user` se buscaba por un lado y el
    `token_record` por otro, cada uno con su propio filtro por `email` — ninguno de los dos pasaba
    por la marca. Con dos cuentas compartiendo correo, un código de recuperación emitido para una
    marca podía resolver el `user` de la otra, y cambiarle la contraseña a ESA, no a la dueña del
    código. Se cierra resolviendo el `user` por `(email, brand_account_id)` y el `token_record` por
    `user_id` ya resuelto, no por `email` otra vez
- **`verify-email`, `/auth/password`, `/auth/logout` y `/auth/refresh` ya usan el proveedor de
  identidad de la marca del usuario, no el proveedor por defecto.** B3 sólo tocó login/register;
  estos cuatro seguían inyectando `get_identity_provider()` a secas. Para un master de una marca con
  Cognito propio, eso habría significado crear su credencial, cambiar su contraseña, cerrar su
  sesión o renovarla contra el pool equivocado. La marca se resuelve de la fila ya identificada
  (`user.brand_account_id` / `current_user.brand_account_id`), no del `Host` — a diferencia de
  login/register/forgot-password, aquí ya hay un usuario antes de necesitar el proveedor
  - **Inerte por diseño, hoy** — igual que el resto de B3: cero `tenant_domains` verificados en
    producción, así que `brand_account_id` es `None` en todas las filas reales y el comportamiento
    no cambia para nadie. Cierra el patrón para cuando exista la primera marca con proveedor propio

## [1.48.0] - 2026-10-02

**Migraciones.** Ninguna. El esquema (`027`/`028`) ya tenía todo lo necesario.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir en
la base.

### Added

- **Rebanada B3: `/auth/login` y `/auth/register` ya resuelven marca por `Host`.** Hasta ahora
  ambos buscaban `User` por correo a secas, ignorando `brand_account_id` — el bug que `v1.47.1`
  dejó anotado explícitamente para `register_user`. La resolución `Host → tenant_domains →
  account_id` (antes solo dentro de `tenant_config.py`) se movió a `app/services/tenancy.py` para
  compartirla; dos dependencias nuevas en `app/api/deps.py` (`get_cuenta_de_marca`,
  `get_identity_provider_para_login`) la conectan a los dos endpoints, incluido el proveedor de
  identidad correcto para la marca resuelta (`proveedor_para_cuenta`, que existía desde B1 sin
  nadie que lo llamara)
  - **Inerte por diseño, hoy.** Cero `tenant_domains` verificados en producción, y
    `nexus-web-page` llama a esta API con una URL absoluta (no una ruta relativa), así que el
    `Host` que ve esta API nunca es el del visitante — eso lo conecta la Fase 4/5, no esta
    rebanada. Todo cae en la marca por defecto, exactamente el comportamiento de antes. Ver §26
    del documento de arquitectura ("regla del resolutor"): la ausencia de marca es un valor
    legítimo y permanente, nunca un error
  - **De paso, `register_user` también deja de nacer con el correo como handle.** Sin esto, dos
    altas con el mismo correo en marcas distintas chocaban en `uq_users_proveedor_external_id`
    (único por proveedor, no por marca) aunque sus `brand_account_id` fueran distintos — el mismo
    patrón que B2 ya había corregido en `accept_invitation`, que `register_user` se había quedado
    sin aplicar
  - **Fuera de esta rebanada, a propósito:** `forgot-password`, `reset-password` y
    `resend-verification` tienen el mismo bug de búsqueda global por correo y quedan para una
    rebanada propia; el *enforcement* de `self_signup_enabled` y adjuntar la cuenta nueva al árbol
    de reventa (`parent_account_id`) es trabajo de Fase 6, no de B3; el "selector de cuenta" sigue
    sin construirse porque hoy ningún mecanismo produce varias cuentas para una misma credencial

## [1.47.1] - 2026-10-02

**Migraciones.** Ninguna. La cabeza sigue en `035_backfill_membresias`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir en
la base.

### Changed

- **`accept_invitation` ya no usa el correo como handle de Cognito en altas nuevas — rebanada B2.** Es un UUID opaco, generado en el momento del alta. Es lo que permite que el mismo correo exista como credenciales distintas en marcas distintas (white-label): Cognito exige que el *username* sea único, y el correo deja de serlo globalmente desde la `028` (`UNIQUE(brand_account_id, email)`). El usuario sigue entrando con correo y contraseña — nunca ve el UUID. Sin migración: `external_id` ya era `text` y se pasa explícito al crear la fila, así que el trigger `users_identidad_before` no lo pisa. Las reactivaciones no cambian (siguen tomando el handle de la fila existente). `register_user` (`/auth/register`) queda fuera de este cambio: sólo crea cuentas bajo la marca por defecto, donde el correo sigue siendo único por `uq_users_correo_marca_por_defecto`

## [1.47.0] - 2026-10-01

**Migraciones**

- `035_backfill_membresias`

**Rollback**: casi siempre basta revertir la imagen (aditiva). Si hace falta
revertir el esquema, `alembic downgrade 034_estado_de_membresia` **antes** de
desplegar el tag anterior.

### Security

- **`POST /teams/{id}/members` ya valida que el usuario agregado pertenezca a la misma cuenta que el team.** Antes aceptaba cualquier `users.id` existente en el sistema — un ADMIN/OWNER de un team podía agregar a alguien de otra cuenta, sin que hubiera ninguna comprobación de tenancy en el camino. Mismo 404 tanto si el usuario no existe como si es de otra cuenta, para no convertir la respuesta en un oráculo. Hallazgo de la revisión del 26/09, cerrado en `team_service.py`. **Queda abierto**: el consentimiento del usuario agregado — la membresía sigue siendo unilateral, sin que medie una invitación aceptada, a diferencia del flujo de `TeamInvite`
- **`POST /organizations/{org}/users` ya valida que el usuario agregado pertenezca a la misma cuenta que la organización.** Mismo hueco que el de `team_service.add_member` arriba, en un endpoint distinto: aceptaba cualquier `users.id` del sistema. Agregar a alguien de **otra organización de la misma cuenta** sigue funcionando — ese es el uso normal del endpoint; el límite es la cuenta, no la organización. Mismo 404 en los dos casos (no existe / es de otra cuenta). Encontrado revisando el rediseño de `DELETE`, sin relación con él

### Fixed

- **Rediseño de `DELETE /organizations/{org}/users/{user_id}`: ya no apaga la cuenta de alguien que todavía tiene a dónde entrar.** Comparaba contra `users.organization_id` — la columna heredada de una sola organización — así que a alguien con dos membresías activas lo podía dejar sin poder entrar a NINGUNA por sacarlo de la que coincidiera con esa columna. Ahora cuenta cuántas membresías `ACTIVE` le quedan en `organization_users` y sólo apaga la cuenta (Postgres + Cognito) si son cero.
  - **Migración `035_backfill_membresias`**, prerrequisito de lo anterior: `accept_invitation` — la vía clásica de alta por correo, la mayoría de las cuentas reales — nunca creó una fila en `organization_users`, sólo escribía `users.organization_id`. La `029` sólo rellenó para `is_master` (cero filas contra producción). Sin este backfill, contar membresías activas habría dado falsos ceros para casi cualquiera. Excluye, igual que la `029`, a quien ya fue dado de baja a propósito (`account_events.org_user_removed`) y a las filas huérfanas (`organization_id` que no existe)
  - **`accept_invitation` corregido** para crear (o reactivar) la membresía en la misma transacción que la fila de `users` — cierra el hueco que motivó el backfill, para que no se vuelva a abrir con cada alta nueva
  - **Hallazgo independiente, cerrado de paso**: `require_organization_role` resuelve el rol vía `OrganizationService.get_user_role`, única fuente de verdad desde el 22/09. Sin fila en `organization_users`, devuelve `None`, y ningún rol —ni siquiera `"member"`— pasaba la comprobación. Cualquier persona invitada por la vía clásica recibía 403 en todo endpoint que pidiera rol, sin relación con el rediseño del `DELETE`; el backfill lo cierra también
  - **`app/api/deps.py`, nuevo `_load_current_user`**: `get_current_user_full`, `resolve_current_organization` y `get_current_user_id` repetían cada una su propia consulta a `users`, así que arreglar el riesgo de fondo en una sola requería tocar las tres. Ahora delegan en un único punto que, además de resolver al usuario, **falla cerrado**: sin una fila `ACTIVE` en `organization_users` para `(user.organization_id, user.id)`, 403 en vez de dejar que `alerts`, `devices`, `units` o `geofences` resuelvan datos contra una organización de la que esa persona ya no es miembro — el caso que el fix de `DELETE` deja abierto si a alguien con dos membresías lo sacan de la que coincide con `users.organization_id` (la columna no se repunta; la Parte 2 del rediseño fue fallar cerrado, no adivinar cuál de las que le quedan es la nueva "principal")
  - 956 tests (ocho nuevos), `ruff`, `black` y `scripts/verificar-deriva.py` sin novedad — todo corrido en contenedor Linux

- **`POST /user-devices/register` ya no reasigna en silencio un `device_token` compartido.** En un aparato con más de una cuenta (familia, flotilla), entrar con la segunda cuenta reasignaba la fila de la primera sin avisar — el usuario anterior dejaba de recibir push sin ningún rastro, ni un evento en Kafka. Ahora, si el token pertenece a otro usuario y sigue activo, esa fila se desactiva explícitamente (evento `DELETE` propio) y se crea una fila nueva para quien se loguea — nunca se reasigna una fila ajena. El comentario de `/deactivate` que ya anticipaba este arreglo (26/09) queda actualizado
- **`opentelemetry-instrumentation-*` 0.48b0 → 0.66b0** (con `opentelemetry-api`/`sdk`/`exporter-otlp-proto-http` 1.27.0 → 1.45.0). El salto deja de importar `pkg_resources` al arrancar, así que cierra los dos riesgos aceptados que dependían de él:
  - **`setuptools` 81.0.0 → 84.0.0** (`PYSEC-2026-3447`), pinneado desde la `v1.44.0` porque la instrumentación vieja no arrancaba con `pkg_resources` removido
  - **`protobuf`** resuelve ahora a 7.36.2 vía `opentelemetry-proto`, que deja de exigir `<5` (`PYSEC-2026-1805`)
  - Las dos entradas se quitan de `osv-scanner.toml`, `scripts/pip-audit-scan.sh` y `docs/security/threat-model.md` — verificado con `pip-audit` y `osv-scanner` en verde sin necesitar la excepción
- **`boto3` 1.43.6 → 1.43.102, `botocore` 1.43.6 → 1.43.102, `s3transfer` 0.17.0 → 0.19.2**: Dependabot los agrupó en dos PR que no mergeaban por separado (#122 solo subía `boto3`, exigiendo `botocore>=1.43.102`; #124 subía `botocore`/`s3transfer` dejando `boto3` atrás, y `s3transfer` 0.19.2 rompe con `boto3` viejo). Van juntos aquí. Cierra #122 y #124
- **`cryptography` 50.0.0 → 50.0.1, `pyseto` 1.9.3 → 1.10.0** (venían en #122, agrupados con el bump de `boto3`)
- Resto de bumps de parche/minor agrupados por Dependabot en #124 (annotated-types, anyio, black, certifi, fastapi-cli, pydantic, pytest, sentry-sdk, uvicorn, entre ~45 más) — sin novedad de superficie
- **`pydantic_core` fijado a 2.46.5, no 2.49.0**: la versión que traía el grupo #124 no es la que `pydantic` 2.13.5 exige (`==2.46.5`); `pip` no lo detectaba porque el conflicto de `boto3`/`botocore` fallaba primero
- **`SQLAlchemy` se queda en 2.0.36**, no sube a 2.1.1 como proponía #124: `sqlmodel` 0.0.22 exige `SQLAlchemy<2.1.0`, y ese paquete no estaba en el grupo. Queda para cuando `sqlmodel` lo permita
- **`urllib3` 2.7.0 → 2.8.0** (CVE-2026-97687, CVE-2026-97688, CVE-2026-97689), de #121 — publicadas después del último verde de `develop`, sin relación con `alembic`/`sqlmodel` de ese PR — mismo patrón que `anyio` en #81 y `brace-expansion`/`fast-uri`/`js-yaml` en `nexus-web-page#77`

### Changed

- **`alembic` 1.13.1 → 1.20.0, `sqlmodel` 0.0.22 → 0.0.47** (grupo *sqlalchemy-stack* de Dependabot, #121). `sqlmodel` 0.0.47 sigue exigiendo `SQLAlchemy<2.1.0` — comprobado instalándolo junto a `SQLAlchemy` 2.1.1 — así que el tope de arriba sigue vigente
- **`fastapi` 0.136.1 → 0.141.1** (grupo *fastapi-stack*, #120)
- **`filelock` 3.29.0 → 4.0.3** (#126)

> **Nota.** Lo que sigue arrastra entradas de varias versiones ya liberadas que
> nunca se movieron a su sección. Se dejan aquí a propósito: atribuirlas exigiría
> saber qué salió en cada tag anterior a `1.25.0`, y adivinarlo produciría un
> historial falso. Las de `1.25.0`, `1.26.0`, `1.27.0`, `1.27.1`, `1.28.0`, `1.29.0`, `1.29.1`,
> `1.30.0`, `1.30.1`, `1.31.0`, `1.32.0`, `1.32.1` y `1.32.2` sí se
> repartieron, derivadas de `git log <tag-anterior>..<tag>`.

## [1.46.0] - 2026-09-30

**Migraciones**

- `034_estado_de_membresia`

**Rollback**: casi siempre basta revertir la imagen (aditiva). Si hace falta
revertir el esquema, `alembic downgrade 033_el_esquema_alcanza` **antes** de
desplegar el tag anterior.

### Added

- `organization_users.status` (034, solo esquema): la baja es la membresía, no la cuenta — semántica cerrada el 28/09. Distinta de `users.status` (029), que decide si la credencial sigue siendo válida
- `PATCH /organizations/{org}/users/{user_id}/status` pausa o reactiva una membresía puntual sin borrarla y sin tocar `users.status` ni el proveedor de identidad. No reemplaza a `DELETE` —que sigue haciendo la baja completa y sostiene la re-invitación por correo— sino que cubre el caso que `DELETE` no resolvía bien: alguien con membresía en dos organizaciones no pierde acceso a la otra por que lo pausen en una
- `_count_owners()` cuenta ahora solo owners **activos**: un owner pausado ya no cuenta como red de seguridad contra vaciar la organización

### Fixed

- `UserOut` expone `status` — faltaba desde que la 029 creó la columna en `users` (v1.32.2). `AdminDashboard.svelte` en `nexus-web-page` comprobaba un campo que nunca llegaba

### Changed

- `GET /internal/accounts` deja de usar `DISTINCT ON` (Postgres-only): el owner se resuelve con `GROUP BY` + `min(email)` para que el query sea válido en SQLite (CI) y en Postgres
- Middleware HTTP que convierte excepciones no manejadas en JSON `{"detail":"Internal server error"}` **dentro** de CORS, para que un 500 no se reporte en el browser como error de CORS
- Engineering foundation (PR-1): blocking CI (`quality` + `security` jobs)
- Soft foundations (PR-2): `.devcontainer/`, `docs/security/threat-model.md`, GitHub issue templates, process ADRs (002, 003)
- Quality gates (PR-3): `CODEOWNERS`, `dependabot.yml`, `docs/GOVERNANCE.md`, OSV-Scanner, `osv-scanner.toml`
- Coverage floor (65% on `app/`) via `pyproject.toml`

- `scripts/gitleaks-scan.sh`, `scripts/pip-audit-scan.sh`, `scripts/osv-scan.sh`, `scripts/setup.sh`
- `.pre-commit-config.yaml` (Ruff, Black, hygiene hooks)
- `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, `docs/RELEASE.md`
- `.editorconfig`, `.python-version`, `.gitleaks.toml`
- GitHub pull request template
- `make validate`, `make scan-secrets`, `make audit-deps`
- Docs: `docs/api/teams.md` documenta los endpoints de teams, miembros, reglas de visibilidad, invitaciones, emergencias y snapshots internos ya presentes en `develop`
- Docs: `docs/api/INDEX.md` incorpora teams y el set completo de `/mobility/devices` y `/mobility/locations` al índice y al mapa de rutas
- Contrato Kafka de `user-devices-updates`: el payload pasa al envelope de control (`event_id`, `event_type`, `entity`, `organization_id`, `data`). La key es el UUID de la fila `user_devices.id`, no el token. **Ya no se envía `unit_id`**. `alert-distributor` tiene que consumir este contrato (deploy de consumers **antes** que esta API)
- Deploy: `deploy.yml` y docker-compose reciben `KAFKA_UNIT_DEVICES_UPDATES_TOPIC` y `KAFKA_USER_UNITS_UPDATES_TOPIC`. Si las GitHub vars del environment `test` no existen, el workflow usa los defaults del código
- Test harness: SQLite keeps JSONB operators (`.astext`) via compile hook; pytest env defaults in `conftest` for runs without `.env`
- CI: Ruff, Black, pytest, and Docker build are blocking (removed `|| true`)
- Deploy workflow: quality gates delegated to CI; deploy only builds and ships on tags
- Deploy workflow: `alembic upgrade head` corre en un contenedor efímero (misma red y `.env`) antes de levantar el contenedor nuevo
- Test harness: session-scoped SQLite metadata patch, GAC auth in `authenticated_client`, telemetry/sims isolation fixes
- Minimum Python version raised to **3.12** (CI, Docker, Black/Ruff targets, docs)
- Dependency security bumps: `cryptography`, `idna`, `python-multipart`, `starlette`, `pyseto`
- Dependency security bumps: `cryptography` 48.0.1 → 50.0.0 (PYSEC-2026-3552/3553/3554), `kafka-python` 2.3.0 → 2.3.2 (PYSEC-2026-2190/2191), `pyasn1` 0.6.3 → 0.6.4 (PYSEC-2026-3455/3456/3457)
- `scripts/pip-audit-scan.sh` ignora `PYSEC-2026-1325` (`ecdsa`, transitivo vía `python-jose`): no hay versión corregida y no es alcanzable — solo verificamos JWT con RS256. Mismo riesgo ya aceptado en `osv-scanner.toml`
- Gitleaks scans working tree only (`--no-git`); doc placeholders sanitized

### Fixed

- **`Subscription.is_active()` lanzaba `TypeError` en cuanto una suscripción entraba en gracia.** `grace_until` es `TIMESTAMP WITH TIME ZONE` y `expires_at` es `TIMESTAMP` sin zona, mientras que `utcnow()` devuelve naive a propósito: comparar `grace_until > utcnow()` da `can't compare offset-naive and offset-aware datetimes`. Es el camino que recorre el código de cobranza al fallar un cobro. No se veía porque los tests corrían sobre SQLite, que devolvía todo naive. Se normaliza en la frontera de comparación con `as_naive_utc()`, siguiendo el patrón que ya usaba `access_control._aware`

- Reasignar un tracker a otra org/unidad no actualizaba caches de `event-processor` / `alert-distributor`: no había evento de control. Quien recibía el push seguía siendo el dueño anterior hasta reiniciar esos servicios
- Auth: las peticiones sin header `Authorization` (o con esquema distinto de Bearer) responden `401` con `WWW-Authenticate: Bearer` en lugar del `403` por defecto de `HTTPBearer`. Los clientes iOS/Android disparan el refresh de token solo con `401`
- `billing.py`: query devices by `device_id` (not legacy `Device.id`) — 8 billing unit tests re-enabled
- User-commands list/sync tests re-enabled on SQLite JSONB paths (2 tests)
- Auth: una caída de Cognito (JWKS inalcanzable y sin caché) ya no se presenta como `401`. En los endpoints de doble autenticación el error 5xx se propaga en vez de caer al camino PASETO y acabar respondiendo `401`, que mandaba al cliente a reautenticarse contra un problema que ninguna credencial arregla — y convertía la caída en una tormenta de peticiones sobre esta API

### Notes

- 24 tests still skipped (device status flow, orders invoice fixture, legacy DeviceService API, device activation) — follow-up PRs

### Security


- Gitleaks + Semgrep + pip-audit + OSV-Scanner in CI `security` job
- `POST /api/v1/mobility/locations` y `/batch` exigen JWT y validan que el `device_id` pertenezca a un dispositivo activo del usuario autenticado. Antes aceptaban cualquier `device_id` sin autenticación, lo que permitía inyectar ubicaciones de terceros al tópico de Kafka
- PASETO: los tokens de compartir ubicación se firman con `SHARE_LOCATION_KEY_B64`, una clave dedicada, en lugar de con `PASETO_SECRET_KEY`. El verificador de esos tokens vive en siscom-api; entregarle la clave de servicio le permitía firmar tokens `internal-*` y llamar a la API interna como administrador. Sin la clave nueva configurada, `/units/{id}/share-location` responde `503` en vez de degradar a la clave de servicio (ver ADR-004)
- `decode_any_token` se elimina: probaba las dos claves contra el mismo token, de modo que un token de compartir ubicación podía acabar aceptado donde se esperaba uno de servicio
- `scripts/paseto_key_fingerprint.py` imprime la huella SHA-256 (12 hex) del material de clave **efectivo**, para comparar entre servicios sin transmitir la clave
- Telemetría: el acceso a un dispositivo deja de ser un booleano y pasa a ser un conjunto de rangos temporales autorizados. Un dispositivo reasignado a otra organización deja de ser legible por la anterior fuera de la ventana en que estuvo asignado
- El resolver de alcance es explícito por sujeto (`ScopeSubject`): `accessible_device_ids`, que decidía a partir del usuario implícito, se elimina

## [1.45.0] - 2026-09-29

**Migraciones**

Ninguna. La cabeza sigue en `033_el_esquema_alcanza`.

**Rollback**: redesplegar el tag anterior. No toca el esquema.

### Removed

- **`POST /auth/refresh` ya no acepta `email` en el cuerpo.** La identidad sale
  sólo de la cabecera `Authorization`, que admite el access token vencido
  (contrato D2, §24). Era el camino heredado por el que se firmaba el
  `SECRET_HASH` cuando handle == correo, y tenía que irse **antes** del primer
  handle UUID de la rebanada B2: en cuanto el handle deja de ser el correo, ese
  camino firma con un valor que el proveedor no reconoce y falla con un 401
  indistinguible de un refresh token inválido.
  - **Se pudo borrar porque ya no lo usa nadie**: `nexus-web` dejó de mandarlo
    en su `v1.18.0` y los dos clientes móviles adoptaron la cabecera el
    28/09/2026. Antes de eso nunca mandaron ninguna de las dos cosas.
  - **Quién lo nota**: un cliente que mande el correo **y** la cabecera renueva
    igual — el campo sobra y Pydantic lo descarta. Quien mande el correo **sin**
    cabecera pasa de 200 a **422**; en la práctica, una pestaña del panel abierta
    desde antes de la `v1.18.0`, que se arregla recargando. Quien no mandaba
    ninguna de las dos seguía recibiendo 422 y sigue igual.
  - **Cómo revertirlo**: sin migraciones, así que basta con desplegar el tag
    anterior. El contrato es aditivo hacia atrás — volver a aceptar el correo no
    rompe a ningún cliente que ya mande la cabecera.

## [1.44.0] - 2026-09-28

**Migraciones**

Ninguna. La cabeza sigue en `033_el_esquema_alcanza`.

**Rollback**: redesplegar el tag anterior. No toca el esquema.

### Security

- `verify_cognito_token` —la puerta de **toda** la API autenticada— exige ahora `iss`, `token_use == "access"` y `client_id`, las mismas comprobaciones que ya hacía el camino del refresco y que ahora comparten las dos. Antes sólo se exigían de verdad la firma y `exp`, así que **un id token del mismo pool autenticaba igual que un access token**: los dos llevan `sub`, y el `sub` es lo único que `deps.py` usa para encontrar la fila del usuario. Un id token viaja a más sitios —es el que lleva el perfil— y no es el token que esta API espera. Medido contra el código anterior: de los siete tests nuevos, **cinco fallan**, incluido el que va por HTTP —un id token abría `GET /api/v1/alerts` con 200—. Pasaban también un token emitido para otra app del mismo pool y uno que declaraba otro `iss`. Revisados los cinco clientes locales (web, Android, iOS, gac-web, orion-web): todos mandan el access token, así que no cambia nada para ellos; si apareciera un cliente que no, lo dice el log `auth.token.token_use_incorrecto` en vez de pasar en silencio
- Tests: `tests/jwt_del_pool.py` centraliza los tokens firmados de verdad y calcula los claims de tiempo con `time.time()`. `utcnow().timestamp()` interpreta el naive UTC como hora local y adelanta seis horas en UTC-6, de modo que el token «vencido a propósito» de `test_auth_refresh_d2` **no vencía** al correr los tests en local y sí en la CI: la relajación de `exp` que ese endpoint necesita sólo se ejercitaba en una de las dos máquinas

## [1.43.0] - 2026-09-26

**Migraciones**

Ninguna. La cabeza sigue en `033_el_esquema_alcanza`.

**Rollback**: redesplegar el tag anterior. No toca el esquema.

### Changed

- `POST /auth/refresh` resuelve la identidad desde la cabecera `Authorization` —el access token que el cliente ya tiene, **admitiendo que esté vencido**— en vez de pedir el correo en el cuerpo. Es el contrato **D2** de §24, y el que sobrevive a la rebanada B2: el handle con el que se firma el `SECRET_HASH` pasa a ser el `external_id` de la fila, que es opaco. **Contrato dual durante la transición**: `email` deja de ser obligatorio pero se sigue aceptando, así que `nexus-web` no cambia; si vienen los dos, gana la cabecera. Sin ninguno de los dos se responde `422`, el mismo código que hoy reciben iOS y Android, que mandan sólo el refresh token. El camino del correo se borra **antes** de que B2 escriba el primer handle UUID

### Security

- `verificar_access_token_para_refresco` valida el access token de Cognito relajando **sólo** `exp`, y por eso comprueba a mano lo que la verificación normal deja pasar: `iss`, `token_use == "access"` y `client_id`. Medido contra `python-jose 3.5.0`: un token **sin** `aud` se acepta aunque se pase `audience=` —el `raise` está comentado en el paquete— y los access tokens de Cognito llevan `client_id`, no `aud`, de modo que el `audience=COGNITO_CLIENT_ID` de `verify_cognito_token` es un no-op para ellos; `token_use` no lo mira nadie. Vive en una función aparte y no tras un parámetro `verify_exp=False`, para que la relajación no quede a un argumento de distancia del camino normal
- `POST /user-devices/deactivate` exige credencial, y sólo apaga el aparato de quien la presenta. No declaraba dependencia de autenticación **ni en el endpoint ni en el montaje del router**: medido contra producción el 26/09/2026, una petición sin cabecera con un `device_token` que existiera apagaba las notificaciones de ese aparato, y con uno inexistente devolvía `404`, lo que servía además de oráculo de existencia. La fila se busca ahora por el par `(device_token, user_id)`: una credencial válida de quien no es dueño recibe `404` y no toca nada. Los dos clientes móviles ya mandaban el access token —y lo hacen antes de cerrar sesión, cuando todavía es válido—, así que no cambia nada para ellos

## [1.42.1] - 2026-09-24

**Lo que la `1.42.0` no consiguió entregar.** Esta versión contiene todo lo de
aquella —que se etiquetó pero nunca llegó a producción— más el arreglo que lo
impedía.

**Migraciones**

- `032_alert_rules_created_by`
- `033_el_esquema_alcanza`

Cabeza: `031_fk_organizacion_unidad` → `033_el_esquema_alcanza`. La `1.42.0` no
movió el esquema: revirtió entero.

**Rollback**: `alembic downgrade 031_fk_organizacion_unidad`, desde la imagen
nueva. Quita las restricciones pero **no devuelve las 45 filas borradas**.

**Qué verificar en el log**, en este orden:

1. Que **no** aparezca el error de propiedad. Si aparece, la migración aborta nombrando todas las tablas ajenas de golpe, antes de tocar nada — no hace falta un despliegue por tabla para descubrirlas.
2. `🔎 plan_capabilities apuntando a un plan inexistente: 45`. Por encima de 200 se planta sola.
3. `🧹 marcadas para borrar 45 filas…` — en futuro a propósito: hasta que la migración termina, nada está confirmado.
4. `Running upgrade` para la `032` y la `033`, una vez cada una.
5. `/health` responde `1.42.1` y `schema_revision: 033_el_esquema_alcanza`.

### Fixed

- El despliegue de la `v1.42.0` **falló y no llegó a producción**: `must be owner of table api_alerts`. `ALTER TABLE` exige ser dueño de la tabla y el rol de migración no lo era de `api_platform.api_alerts` ni de `public.trips` — las dos pertenecían a `postgres`. Se les cambió el dueño fuera de banda, como `postgres`, tras comprobar que no tenían chunks ni secuencias asociadas
- La `033` pregunta ahora **por todas las tablas que va a alterar antes de empezar**, y si hay alguna ajena aborta nombrándolas todas. Fallar de una en una son tantos despliegues fallidos como tablas; preguntar de golpe cuesta una consulta. Va antes del borrado, así que un fallo ahí no deja nada a medias
- El mensaje de la limpieza decía `🧹 borradas 45 filas` **dentro de la transacción**, así que al revertir el log afirmaba algo que no había ocurrido. Ahora habla en futuro hasta que la migración termina

## [1.42.0] - 2026-09-24

> **Esta versión se etiquetó pero nunca llegó a producción.** Su despliegue
> falló en las migraciones con `must be owner of table api_alerts`, y como las
> migraciones corren antes de sustituir el contenedor, el anterior siguió
> sirviendo y el esquema se quedó en la `031`. Lo que sigue describe lo que
> entrega de verdad la **`1.42.1`**.

Cierra la deriva entre los modelos y el esquema, y arregla un 500 vivo. **Es la
migración más grande de la serie.**

**Migraciones**

- `032_alert_rules_created_by`
- `033_el_esquema_alcanza`

Cabeza: `031_fk_organizacion_unidad` → `033_el_esquema_alcanza`

**Rollback**: `alembic downgrade 031_fk_organizacion_unidad` —desde la imagen
nueva, antes de desplegar un tag anterior—. Quita las restricciones, pero
**no devuelve las 45 filas borradas**: un borrado no se deshace, y si hicieran
falta salen de una copia de seguridad.

**Qué verificar en el log**, en este orden:

1. `🔎 plan_capabilities apuntando a un plan inexistente: 45`. Si el número se dispara por encima de 200, la migración **se planta sin borrar nada** — es el techo puesto a propósito, no un fallo que haya que forzar.
2. `🧹 borradas 45 filas de configuracion inalcanzable`.
3. `Running upgrade` para la `032` y la `033`, una vez cada una.
4. Si aparece un fallo por `lock_timeout` o `statement_timeout`: los 17 `SET NOT NULL` recorren su tabla bajo `ACCESS EXCLUSIVE`, y en `commands` o `devices` eso puede no caber en la ventana. La migración aborta **entera**, el contenedor anterior sigue sirviendo, y se reintenta en un momento más tranquilo.
5. `/health` responde `1.42.0` y `schema_revision: 033_el_esquema_alcanza`.

### Fixed

- Un viaje sin terminar devolvía **500**. `TripBase.end_timestamp` era obligatorio y `build_trip_out` le pasaba `trip.end_time` tal cual, así que Pydantic reventaba al serializar. En producción hay **cuatro** viajes así. Ahora el campo admite nulo, que es lo que significa un viaje en curso — y lo que el propio código ya suponía en la línea de encima, donde se protege con `if trip.start_time and trip.end_time` para calcular la duración
- `alert_rules.created_by` era `NOT NULL` **y** su clave foránea `ON DELETE SET NULL`: las dos cosas no pueden cumplirse a la vez, así que borrar a quien creó una regla fallaba con `null value in column "created_by"`. La `032` quita el `NOT NULL`, que es lo que el modelo ya decía por escrito
- `alert_rules.fingerprint` y los `created_at` de `account_users` y `capabilities` se declaraban opcionales en el modelo y obligatorios en la base. Ahora el modelo dice la verdad. Al hacerlo salió un test que insertaba `fingerprint` nulo y pasaba **sólo porque el harness construye el esquema desde los modelos** — contra producción habría fallado

### Added

- Migración `033`: **17 columnas pasan a `NOT NULL` y entran 8 claves foráneas**, con lo que el esquema alcanza a lo que los modelos declaraban. El `ON DELETE` de cada una sale de la metadata del modelo, no de lo que parezca razonable: cuatro declaran `CASCADE` y cuatro no declaran nada
- Se borran **45 filas de `plan_capabilities`** que apuntaban a planes inexistentes: configuración inalcanzable, porque a una `plan_capability` se llega por su plan. El borrado está acotado — por encima de 200 la migración se planta en vez de decidir sola
- `trips.device_id` entra **`NOT VALID`**: dos viajes de equipos dados de baja, y el historial vale más que la validez retroactiva
- `OTLP_ENDPOINT` viaja del workflow al `.env` que él mismo genera en la EC2 y de ahí al contenedor. Hasta ahora la API no tenía forma de encenderse sin tocar código: el corte 2 cableó el sitio y dejó esta punta sin hacer. **Vacía o sin definir = silencio**, que sigue siendo el valor por defecto
- `docs/runbook.md` dice ahora **dónde** se define la variable — entorno `test` de cada repositorio — en vez de «setearla en runtime»

### Changed

- `tests/schema/deriva-conocida.toml` **queda vacío**. Nació el 23/09 con 32 entradas, al enseñarle al comparador a mirar restricciones, y esta release lo drena entero. A partir de ahora, cualquier columna que el modelo declare distinto de la base se ve el mismo día, en la CI del PR que la introduzca

## [1.41.0] - 2026-09-24

Cierra el aislamiento por los dos lados y le pone ojos al comparador. **Toca el
esquema de `units`.**

**Migraciones**

- `031_fk_organizacion_unidad`

Cabeza: `030_fk_organizacion_usuario` → `031_fk_organizacion_unidad`

**Rollback**: `alembic downgrade 030_fk_organizacion_usuario` —desde la imagen
nueva, antes de desplegar un tag anterior— quita la restriccion y la
obligatoriedad. No reescribe datos ni toca filas.

**Que verificar en el log del despliegue**, en este orden:

1. `🔎 units.organization_id: 0 sin valor, 0 apuntando a una organizacion inexistente`. Si no son ceros, **la migracion se planta sola** sin tocar nada: el despliegue aborta con el contenedor anterior sirviendo, y hay que mirar esas filas antes de reintentar.
2. `Running upgrade 030_fk_organizacion_usuario -> 031_fk_organizacion_unidad`, exactamente una vez.
3. `/health` responde `1.41.0` y `schema_revision: 031_fk_organizacion_unidad`.

### Added

- Migración `031`: `units.organization_id` pasa a `NOT NULL` y recibe su clave foránea a `organizations`. Es la otra mitad del predicado de aislamiento (`Unit.organization_id == current_user.organization_id`), escrito a mano en más de veinte endpoints — hasta ahora la base admitía una unidad apuntando a una organización inexistente, o a ninguna
- A diferencia de la `030`, la restricción entra **validada**: la medición contra producción dio `0 sin valor, 0 apuntando al vacío` sobre 26 filas, así que no hay nada que perdonar ni deuda que anotar. Y su guardia es más estricto justamente por eso: si encuentra una fila rota se planta, en vez de tolerarla
- El comparador de deriva mira ahora **nulabilidad y claves foráneas**, contra la línea base de `tests/schema/deriva-conocida.toml`. Hasta hoy sólo comparaba presencia de tablas y columnas por nombre, así que su «sin deriva» llevaba meses siendo cierto y a la vez engañoso: `users.organization_id` era `NULL` sin restricción mientras el modelo la declaraba `NOT NULL` con `ForeignKey`
- La línea base se midió con **32 divergencias** —23 de nulabilidad y 9 claves foráneas que el modelo declara y la base no tiene— y esta misma release ya poda dos de ellas al cerrar `units`, así que **queda en 30**. Falla si aparece una nueva **y también** si una deja de ocurrir y nadie la quita de la lista

## [1.40.0] - 2026-09-23

Dos cosas, y la primera toca el esquema de `users`, que se lee en **cada
peticion autenticada**.

**Migraciones**

- `030_fk_organizacion_usuario`

Cabeza: `029_estado_de_usuario` → `030_fk_organizacion_usuario`

**Rollback**: `alembic downgrade 029_estado_de_usuario` —desde la imagen nueva,
antes de desplegar un tag anterior— quita la restriccion y la obligatoriedad. No
reescribe datos ni toca filas.

**Que verificar en el log del despliegue**, en este orden:

1. `🔎 users.organization_id: 0 sin valor, 7 apuntando a una organizacion inexistente`. Si los numeros no son esos, algo cambio desde la medicion del 23/09 y hay que parar.
2. `Running upgrade 029_estado_de_usuario -> 030_fk_organizacion_usuario`, exactamente una vez.
3. Si aparece un fallo por `lock_timeout`, el despliegue aborta sin tocar nada y el contenedor anterior sigue sirviendo. Es el comportamiento correcto: se reintenta, no se fuerza.
4. `/health` responde `1.40.0`, `environment: production` y `schema_revision: 030_fk_organizacion_usuario`.

### Added

- Migración `030`: `users.organization_id` pasa a `NOT NULL` y recibe su clave foránea a `organizations`, que el modelo declaraba desde hace meses y la base no tenía. La `014` sí la creaba, pero empieza con un `return` temprano si no existe `users.client_id` — y en producción el rename se había hecho por fuera de alembic, así que pasó de largo sin hacer nada y sin fallar
- La restricción entra como `NOT VALID`: se exige a **todo INSERT y UPDATE** desde el primer momento, y sólo se salta la verificación de las siete filas anteriores que apuntan a una organización inexistente. Queda consultable en `pg_constraint.convalidated`, y se cierra con `VALIDATE CONSTRAINT` el día que se decida qué hacer con ellas

### Fixed

- `DEPLOY_ENV` traía `local` por defecto y nadie lo inyectaba, así que la `v1.39.0` salió a producción anunciando `"environment": "local"` en `/health`. El default pasa a `unknown` —declarar que no se sabe— y el deploy escribe `production` en el `.env` que él mismo genera. Importa más de lo que parece: en cuanto haya collector, esa etiqueta va en cada traza y cada métrica, y es por donde se filtra un dashboard

## [1.39.0] - 2026-09-23

Observabilidad OpenTelemetry, **inerte mientras `OTLP_ENDPOINT` este vacio**:
sin endpoint no se registran providers y la API se comporta como antes. Se
libera sola, antes de la FK de `users.organization_id`, justo para que su
efecto sea facil de comprobar: si algo se movio, se movio por otra cosa.

**Migraciones**

Ninguna. La cabeza sigue en `029_estado_de_usuario`.

**Rollback**: redesplegar el tag anterior. No toca el esquema.

### Added

- Observabilidad OpenTelemetry (`app/observability/`): traces, logs JSON con
  `trace_id` y scrubber de PII, métricas `auth_attempts_total` /
  `active_sessions_total` / `api_errors_total`. Con `OTLP_ENDPOINT` vacío la
  API no exporta nada. `GET /health` incluye `environment` y `version`
- Fichero `VERSION` en la raiz como fuente de la version del build, bumpeado por el commit de release junto al corte del CHANGELOG (`docs/RELEASE.md`)

### Changed

- `SERVICE_VERSION` sale de `VERSION` y ya no de una variable de entorno que nadie inyectaba. Si el fichero falta, el valor es `unknown`: declarar que no se sabe en vez de anunciar un numero inventado
- El `x-request-id` entrante se valida (128 caracteres, juego limitado) y se descarta entero si no sirve, en vez de llegar tal cual a los logs y a la respuesta
- CORS expone `X-Request-ID`, para que el browser pueda leer el identificador que se le devuelve
- Los logs dejan de imprimir el email del usuario y pasan a `user_id`

### Fixed

- Los logs de los 500 salian sin `request_id` ni `trace_id`: el middleware que los pone quedaba por dentro del manejador de excepciones y su `finally` ya habia borrado el contexto
- `api_errors_total` etiquetaba con el path crudo, UUIDs incluidos — cardinalidad sin techo en el backend de metricas. Ahora usa la plantilla de la ruta, y `unmatched` cuando no caso ninguna
- `reset_telemetry_for_tests()` no limpiaba los instrumentos cacheados, asi que uno creado antes del setup se quedaba no-op para siempre

## [1.38.0] - 2026-09-23

**Migraciones.** **Ninguna.** Revisión `029_estado_de_usuario` antes y después; la señal correcta
es la **ausencia** de `Running upgrade`.

**Rollback — leer antes de revertir.** Volver a `v1.37.0` **reabre la puerta de emisión**: cualquiera
con sesión en Nexus vuelve a poder acuñarse un `GAC_ADMIN` de treinta días. Si hay que revertir por
otra razón, arreglar hacia delante.

**Ruptura de contrato, y por qué sale como minor.** `POST /api/v1/auth/internal` **desaparece**.
Estrictamente es una ruptura, pero **no tiene consumidores**: cero referencias en los nueve
repositorios, medido antes de decidir. Un `404` donde nadie llama no rompe a nadie. Si algo
empezara a dar `404` contra esa ruta, la respuesta **no es reponerla** sino darle a ese cliente el
camino de GAC, que es el legítimo.

**Qué comprobar después.** Que GAC sigue emitiendo y usando sus tokens con normalidad — no debería
notar nada, porque los firma en su propio proceso.

### Security

- **Se elimina `POST /api/v1/auth/internal`.** Firmaba un PASETO de servicio con el `service` y el
  `role` que pidiera quien llamara, **hasta 720 horas**, y como única autorización un token de
  Cognito válido — sin mirar rol. **Cualquiera con sesión en Nexus se acuñaba un `GAC_ADMIN` de
  treinta días**, y con él entraba en todo `/internal/*`
  - Eso hacía **esquivable el arreglo de la `v1.36.0`**: de poco sirve exigir PASETO si cualquiera
    puede fabricarse uno. Verificado por ejecución
  - **Se borra en vez de restringirse porque no lo llamaba nadie**: cero referencias en los nueve
    repositorios. GAC firma sus propios tokens con `create_app_token`, detrás de su
    `require_roles(["admin"])`. Lo único que lo mencionaba era documentación vieja — incluida la de
    `gac-web`, que decía usarlo cuando su código va por `gac-api` desde hace tiempo
  - **Doce documentos avisaban de protecciones que ningún código sostenía** («no debe exponerse
    públicamente», «protegerlo con firewall o VPN»). Todos marcados; el ADR-004 recibe una nota
    fechada al final en vez de una edición del cuerpo, que borraría el rastro de la decisión
  - Se encontró **por accidente**, al perderse el token de operación y buscar cómo emitir otro

## [1.37.0] - 2026-09-22

**Migraciones.** **Ninguna.** Revisión `029_estado_de_usuario` antes y después; la señal correcta
es la **ausencia** de `Running upgrade`.

**Rollback.** Redesplegar `v1.36.0`. Se pierde la reconciliación del proveedor y vuelve el atajo
que responde «sincronizado» sin preguntar.

**De dónde sale esta release.** De ejecutar las bajas de los seis huérfanos y ver qué se rompía.
Ninguno de estos dos arreglos se habría encontrado leyendo el código: salieron de usarlo contra
producción, y los dos los destapó que el endpoint **informe** `proveedor_sincronizado` en la
respuesta en vez de mandar el fallo al log.

**Qué se arregló fuera del código, y no viaja en este tag.** Al rol `EC2-SISCOM-SES-Role` le
faltaba `cognito-idp:AdminDisableUser`; las seis primeras bajas escribieron `INACTIVE` en la base y
dejaron las credenciales vivas. El permiso se añadió en AWS el mismo día. **Conviene auditar esa
política entera**: es un rol de SES al que se le han ido colgando responsabilidades de Cognito, y
los permisos que nunca se han ejercido pueden estar fallando en silencio — `AdminEnableUser` lo
estaba, y sin él `accept_invitation` habría devuelto `500` al readmitir a cualquiera.

### Fixed

- **`PATCH /internal/users/{id}/status` reconcilia el proveedor siempre, aunque la fila ya esté en
  ese estado.** Antes cortaba en seco y respondía `proveedor_sincronizado: true` **sin haber
  hablado con nadie**, para ahorrar tráfico contra Cognito
  - El razonamiento confundía dos cosas: refrescar una pantalla es un `GET`, no un `PATCH`. Ese
    tráfico nunca llegaba por aquí
  - Y el atajo tenía un fallo peor que el tráfico que ahorraba: **cuando la fila y el proveedor
    divergen, era lo único que podía reconciliarlos y se negaba a intentarlo**. Pasó en producción
    el 22/09: seis bajas escribieron `INACTIVE` en la base y fallaron contra Cognito por un permiso
    de IAM que faltaba (`AdminDisableUser`, sobre el rol `EC2-SISCOM-SES-Role`). Al reintentar, el
    endpoint respondía «sin cambio, todo sincronizado» —falso sobre un estado roto— y hubo que
    rodearlo a mano con un ciclo `ACTIVE`/`INACTIVE`
  - El test que lo cubría afirmaba justo lo contrario, así que se sustituye por su inverso, más
    uno para el caso de divergencia que se dio de verdad
- **«No pude deshabilitar» y «no había nada que deshabilitar» dejan de ser lo mismo**, y el
  significado depende de la dirección
  - Hacia `INACTIVE`, que no exista credencial **es** el estado deseado: sin credencial no hay
    forma de autenticarse. Se reporta como sincronizado, porque decir lo contrario mandaría a
    alguien a buscar una credencial viva que no existe
  - Hacia `ACTIVE` **no** lo es: la fila diría que la persona está activa y no podría entrar. Eso
    es divergencia real, y el arreglo es crearle credencial, no reintentar
  - Medido el 22/09: dos de los siete huérfanos —`borrar@hotmail.com` y `kibewac890@emaxasp.com`,
    el segundo sin un solo inicio de sesión— devolvían `UserNotFoundException` en las dos
    direcciones

## [1.36.0] - 2026-09-22

**Migraciones.** **Ninguna.** Revisión `029_estado_de_usuario` antes y después; la señal correcta
es la **ausencia** de `Running upgrade`.

**Rollback.** Redesplegar `v1.35.0` **reabre el agujero**. Si hay que revertir por otra razón,
revertir a `v1.35.0` deja el plano de control abierto otra vez: preferible arreglar hacia delante.

**Por qué sale sola y cuanto antes.** Es un arreglo de seguridad, y la `v1.35.0` —desplegada hoy
mismo— añadió la ruta que más daño hacía. Va sin nada más dentro para que el despliegue no tenga
que sopesar otros riesgos.

**Qué comprobar después.** Que GAC sigue funcionando. Usa PASETO por `getInternalToken()` contra
`/internal/tokens/app` de `gac-api`, que emite `service: gac` / `role: GAC_ADMIN`, así que su
camino no cambia. **Si algo de GAC empieza a dar 403**, es que alguna llamada iba con credenciales
de usuario y hay que darle su propia ruta — no reabrir ésta.

### Security

- **El plano de control estaba abierto a cualquier usuario autenticado.** `get_auth_cognito_or_paseto`
  intenta Cognito primero y, si el token es válido y el usuario existe, concede acceso **sin mirar
  ningún rol**: `required_service` y `required_role` se aplicaban sólo al camino PASETO. Cualquiera
  que pudiera iniciar sesión en Nexus podía llamar a las **20 rutas de escritura** de `/internal/*`
  — desactivar a cualquier usuario, suspender organizaciones, cancelar suscripciones, borrar planes
  - **Verificado por ejecución**: un usuario normal recibió `200` de
    `PATCH /internal/users/{id}/status` y dejó a la víctima en `INACTIVE`
  - Se cierra con `get_auth_solo_servicio`, que **sólo acepta PASETO**, en los ocho módulos internos
  - **`trips` y `commands` no se tocan, a propósito**: declaran el mismo `required_service` pero son
    endpoints de usuario — `nexus-web` llama a `/units/{id}/trips` con token de Cognito y los
    móviles también. Cerrar la factory entera habría roto la pantalla de viajes
  - **El test que debía cubrirlo preguntaba lo que no era**: mandaba la petición *sin cabecera* y
    comprobaba el 401. La pregunta no era «¿rechaza a quien no trae token?» sino «¿rechaza a quien
    trae **otro** token?». Ahora existen las dos
  - Detalle completo en `docs/security/plano-de-control-abierto.md`

## [1.35.0] - 2026-09-22

**Migraciones.** **Ninguna.** La revisión sigue en `029_estado_de_usuario` antes y después: la
señal correcta en el log del despliegue es la **ausencia** de `Running upgrade`.

**Rollback.** Redesplegar `v1.34.0`. No hay esquema que revertir. Lo que se pierde al revertir es
la única vía por API para tocar a los huérfanos — se vuelve a depender de SQL a mano.

**Minor.** Dos endpoints nuevos, `GET /internal/users` y `PATCH /internal/users/{id}/status`.
Aditivo: nada de lo que existía cambia de forma ni de conducta.

**Para qué se despliega esta release, en concreto.** Para poder desactivar por API a **seis de los
siete huérfanos** —decididos uno por uno el 22/09 con sus datos delante: ninguno tiene unidades,
dispositivos ni equipos, y ninguno tiene una organización viva a la que ser reasignado—. El
séptimo, `fer.garrido.chvz@gmail.com`, es de Geminis y **se arregla, no se desactiva**; su destino
sigue sin decidirse porque no tiene ninguna cuenta con organizaciones vivas.

**Qué comprobar después.** El reparto de `users.status` pasa de `ACTIVE: 23` a
`ACTIVE: 17, INACTIVE: 6` **sólo cuando se ejecuten las bajas**, que es un paso aparte y manual.
Si cambia antes, o cambia de otra forma, hay un camino marcando filas sin que nadie lo pida.

### Added

- **Superficie interna de usuarios para GAC** — `GET /internal/users` y
  `PATCH /internal/users/{id}/status`, con token PASETO de servicio (`gac` / `GAC_ADMIN`)
  - **Direcciona al usuario por su id y no pasa por organización, y ése es el punto.** Los siete
    huérfanos **no se pueden tocar** por `DELETE /organizations/{org}/users/{id}`: su
    `organization_id` apunta a una organización que no existe, así que `_verify_org_access` falla
    antes de llegar al usuario. El endpoint que la `v1.34.0` creó justo para desactivar gente no
    puede desactivarlos
  - `orphaned=true` promueve a endpoint el contador (4) del runbook de la 029, que hasta ahora era
    SQL suelto
  - El refuerzo en el proveedor va **después** del commit y **se informa en la respuesta**
    (`proveedor_sincronizado`) en vez de tragárselo: permite a GAC enseñar «desactivado, pero la
    credencial sigue viva» en vez de mentir
  - **El harness resultó ser más estricto que producción.** El modelo declara
    `ForeignKey("organizations.id")` en `users.organization_id` y `create_all()` la crea; el
    esquema productivo **sólo tiene un índice**. Sin quitar esa restricción en la prueba, el caso
    que este endpoint existe para resolver **no se puede escribir como test** — la base de pruebas
    lo prohíbe y la de verdad lo contiene siete veces
- **Un test que 1 de cada 63 veces no probaba nada.**
  `test_decode_share_token_returns_none_for_tampered_token` sustituía el carácter `token[-3]` pero
  elegía el reemplazo mirando `token[-1]`: cuando el antepenúltimo ya era una `X`, `bad` salía
  **idéntico al original** y el test decodificaba un token intacto. Tasa medida sobre 200 000
  tokens simulados: **1,57 %**. Tumbó la CI del PR #100, que no tenía nada que ver
  - Además del arreglo, el test ahora **afirma que manipuló algo** (`assert bad != token`) antes de
    afirmar nada más. Sin esa línea puede volver a quedarse sin tocar el token y nadie se entera
    hasta que falla, meses después, en una corrida ajena
- **CI: adiós a Node 20.** `actions/checkout`, `actions/setup-python` y `actions/upload-artifact`
  pasan de `v4` a `v7`. GitHub ya forzaba esas tres a correr en Node 24 y lo avisaba en cada
  corrida; las versiones nuevas lo declaran. De paso se unifican las `checkout`, que convivían en
  `v4` y `v6` en el mismo repositorio
  - **`appleboy/scp-action` y `appleboy/ssh-action` se quedan como están**, a propósito: el log del
    workflow de despliegue **no emite ningún aviso**, así que no están afectadas. Viven en el
    camino del despliegue y sólo se validan desplegando — no hay razón para arriesgarlo por un
    aviso que no existe

## [1.34.0] - 2026-09-22

**Migraciones.** **Ninguna.** La revisión sigue en `029_estado_de_usuario` antes y después: la
señal correcta en el log del despliegue es la **ausencia** de `Running upgrade`. Si aparece, parar.

**Rollback.** Redesplegar el tag anterior (`v1.33.0`). No hay esquema que revertir. Lo que sí
vuelve es el *fallback* de `is_master` y la imposibilidad de reinvitar a un usuario dado de baja.

**Por qué minor, y por qué el método de §23 no lo habría dicho.** El contrato OpenAPI es
**estructuralmente idéntico** al de la `1.33.0`: comparando `app.openapi()` en un worktree de cada
rama, la única diferencia en 25 985 líneas es el texto de una descripción. Y aun así es minor,
porque lo que cambia es **conducta**: `invite_user` acepta un caso que antes devolvía 400, y
`DELETE …/users/{id}` gana un efecto que antes no tenía. La comparación de OpenAPI detecta
rupturas de forma y es **ciega a los cambios de comportamiento** — aplicada mecánicamente, esto se
habría etiquetado como patch.

**Qué mirar en este despliegue, además de lo de arriba.** Es la primera release con código capaz
de escribir `users.status`. Hoy el reparto es `ACTIVE: 23`; conviene volver a correr la consulta
del punto 5 del runbook unos días después. Si aparece algún `INACTIVE` que nadie pidió, hay un
camino marcándolo sin querer.

### Changed

- **El código que usa `users.status` — la mitad *contract* de la `029`.** Cierra el callejón sin
  salida que ya ocurría en producción: se sacaba a alguien de la organización, la fila de `users`
  sobrevivía intacta, y al reinvitarlo `invite_user` la encontraba y respondía 400 sin que hubiera
  ningún endpoint capaz de resolverlo
  - `DELETE /organizations/{org}/users/{user_id}` **marca la fila `INACTIVE`** además de borrar la
    membresía, y sólo cuando la organización es la suya — alguien puede ser miembro de varias. La
    fila **no se borra**: veinte FK la referencian, varias en cascada
  - `invite_user`, `resend_invitation` y `accept_invitation` dejan de rechazar a un usuario
    `INACTIVE`. `accept_invitation` **reactiva esa misma fila**, con su id: es lo que conserva sus
    unidades y dispositivos, y lo único posible — los índices de la 028 no filtran por estado, así
    que Postgres rechazaría una fila nueva con el mismo correo
  - **El handle de la reactivación sale de `external_id`, no del correo.** Hoy coinciden; con
    handles UUID (rebanada B2) dejarán de coincidir, y reconstruirlo fallaría en silencio
  - `IdentityProvider` gana `deshabilitar()` y `habilitar()` (`admin_disable_user` /
    `admin_enable_user`). Es **refuerzo, no el dato**: la fuente de verdad es `users.status`, y por
    eso el fallo del proveedor se registra pero no tumba la baja
- **Se borra el *fallback* de `is_master`** en `OrganizationService.get_user_role`. Era una segunda
  fuente de verdad sobre el rol, y tenía un fallo propio: a un master al que le borraban la
  membresía no se le quitaba el rol. Lo autorizó una medida — el contador (a) del runbook de la
  029 dio `0` contra producción el 21/09
- **CI: `cancel-in-progress`.** Un push nuevo cancela la corrida anterior de la misma rama, que
  juzga código ya reemplazado. **Excepto en `master`**, donde la corrida es la que valida el commit
  que se va a etiquetar
- **El harness de tests deja de sondear Kafka al arrancar la app.** `_stub_kafka_producers()` ya
  silenciaba los seis productores, pero `check_kafka_accessibility()` vive en el `lifespan` y no es
  una dependencia, así que ningún `dependency_overrides` lo alcanzaba — y `client` abre
  `TestClient(app)` **por test**. Son 245 de los 849 tests, y en CI cada uno costaba 3,02 s
  clavados (`api_version_auto_timeout_ms: 3000`): **740 s de los 780 s** del paso de tests.
  Verificado con un sondeo lento simulado: los mismos 7 tests pasan de 22,00 s a 0,74 s

## [1.33.0] - 2026-09-21

**Migraciones.** **Ninguna.** La revisión sigue en `029_estado_de_usuario` antes y después. La
señal correcta en el log del despliegue es la **ausencia** de `Running upgrade`; si aparece, algo
va mal y hay que parar.

**Rollback.** Redesplegar el tag anterior. No hay esquema que revertir.

**Por qué minor y no patch.** El contrato OpenAPI cambia, y de forma aditiva: un campo opcional
nuevo en `RefreshTokenResponse`. Comparado generando `app.openapi()` en un worktree de cada rama,
el mismo método que cerró la `1.30.1` como patch — ahí el contrato era byte-idéntico y aquí no.

### Added

- **`POST /auth/refresh` devuelve `refresh_token`** cuando el proveedor da uno nuevo. Hoy este pool
  no rota (`RefreshTokenRotation: null`), así que el campo sale `null` y **nada cambia para ningún
  cliente**
  - Es el **paso 1 del orden de §24, y va antes de activar la rotación, no después**. Con rotación,
    Cognito devuelve un refresh token nuevo en cada renovación y el anterior caduca pasado el
    periodo de gracia. El endpoint lo tiraba: `Sesion.refresh_token` ya venía del proveedor desde
    la `1.30.1`, pero ni el código lo copiaba ni el schema lo declaraba. Activar la rotación así
    manda a todo el mundo a la pantalla de login, sin nada en los logs que lo explique
  - `nexus-web` ya guarda el token si viene (`setSession()`); iOS y Android tendrán que hacerlo
    cuando arreglen su refresh, que hoy devuelve 422
  - Dos tests, y el del token rotado **verificado quitando la línea del arreglo**: falla con
    `AssertionError` y vuelve a verde al restaurarla

### Changed

- **CI: `pytest` reporta las 25 pruebas más lentas** (`--durations=25`). El job `quality` tarda
  ~14,5 min y nadie sabía en qué. Medido sobre la corrida `35646430146`: de 874 s, **786 s son el
  paso de tests** y todo lo demás suma 88 s. El primer desglose dice que **no hay ningún test
  lento** — hay ~250 pagando un coste fijo de 3,02 s en `setup`, en módulos que no comparten nada.
  El mismo conjunto tarda 23 s en local, así que el coste es del entorno de CI y no de los tests.
  Queda abierto qué lo produce

### Fixed

- `docs/runbooks/desplegar-estado-de-usuario.md` deja de decir «No se ha desplegado» y **anota sus
  seis contadores**, medidos contra producción: (a), (b), (c) y el relleno en `0`, siete huérfanos,
  y `ACTIVE: 23` sin otros valores
  - **(a) = 0 es lo que autoriza borrar el *fallback* de `is_master`** en
    `OrganizationService.get_user_role`, que abre el release siguiente
  - (4) junto a (5) dicen algo que «los siete huérfanos» dicho suelto escondía: son **siete sobre
    veintitrés**, casi un tercio de la tabla

## [1.32.2] - 2026-09-21

**Migraciones.** Una: `029_estado_de_usuario` — **la misma que la `1.32.0` y la `1.32.1`
anunciaron y no llegaron a aplicar**. Cabeza: `028_identidad_esquema` → `029_estado_de_usuario`.

**Rollback.** Basta redesplegar el tag anterior: la migración es aditiva y el código de `1.31.0`
ignora la columna que no conoce.

### Fixed

- **El relleno excluye las organizaciones inexistentes.** El despliegue de la `1.32.1` falló en
  400 ms con `ForeignKeyViolation`: la organización del primer usuario del relleno **no existe en
  `organizations`**
  - **La premisa era falsa.** Se había medido «siete usuarios con `is_master` y sin membresía
    OWNER» y se concluyó que eran **masters heredados**. Al medir los huérfanos salieron
    **exactamente los mismos siete**. La causa es circular: **no tienen membresía porque su
    organización no existe** — `organization_users.organization_id` tiene FK a `organizations`, así
    que esa fila nunca pudo crearse. No son heredados: son **huérfanos**
  - **El relleno inserta cero filas**, y nunca iba a insertar otra cosa. Se conserva con el
    `EXISTS` porque es el invariante correcto y hará lo suyo si algún día aparece un master con
    organización real y sin membresía
  - **El *fallback* de `is_master` se puede borrar sin relleno ninguno**: lo único que sostiene son
    huérfanos, a los que da «OWNER de una organización que no existe». Al quitarlo pasan a `None`,
    que no es menos acceso — es el mismo, dicho con verdad
  - **Hallazgo colateral, y es el que más pesa**: `users.organization_id` **no tiene clave foránea
    en producción**. El DDL sólo declara un índice; el modelo sí la declara. Es deriva que el
    comparador no ve porque mira columnas y no restricciones — sobre **la columna de la que cuelga
    la autorización de 62 endpoints**. Añadirla exige resolver antes los siete huérfanos
  - Test `test_master_con_organizacion_inexistente_no_tumba_la_migracion`, **verificado quitando el
    `EXISTS`**: reproduce el `ForeignKeyViolation` exacto de producción
- **Corregida una afirmación falsa** que entró con la `1.32.0`: decía que una de las siete era la
  cuenta de Jesús y que quitar el *fallback* sin rellenar le habría costado el OWNER de su
  organización. Su organización no existe, así que el *fallback* sólo le daba OWNER de algo que no
  está. Corregido en la migración, el runbook y este changelog
- **El runbook, coherente de punta a punta.** Los contadores llevan el `EXISTS`; el del relleno pasa
  de «debería ser 7» a **debe ser 0**; y se añaden dos informativos — los huérfanos (que **no** son
  cero: son 7 y esta release no los toca) y el reparto de `status`

## [1.32.1] - 2026-09-21

> ### ⚠️ Etiquetada, pero **tampoco llegó a producción**
>
> Esta vez no se colgó: falló en **400 ms** con `ForeignKeyViolation` sobre
> `organization_users_organization_id_fkey`. El `lock_timeout` hizo su trabajo —el `ALTER`
> tomó su bloqueo al instante— y lo que salió fue un problema distinto y anterior: **siete
> usuarios cuya organización no existe**. Producción siguió en `v1.31.0` con el esquema en
> `028`.
>
> **Lo que esta versión describe se liberó realmente en la `1.32.2`.**

**Migraciones.** Una: `029_estado_de_usuario` — **la misma que la `1.32.0` anunciaba y no llegó a
aplicar**. Cabeza: `028_identidad_esquema` → `029_estado_de_usuario`.

**Rollback.** Idéntico al de la `1.32.0`: basta redesplegar el tag anterior, porque la migración es
aditiva y el código de `1.31.0` ignora la columna que no conoce.

> **Este downgrade no es del todo simétrico, y es deliberado.** Quita `users.status` y su `CHECK`,
> pero **no borra las siete membresías `owner` que el relleno creó**. Hay un test que lo fija.

### Fixed

- **La `029` ya no puede colgarse esperando un bloqueo.** El despliegue de la `1.32.0` se quedó
  **9 m 42 s** en el `ADD COLUMN` hasta que el canal SSH se rindió. `ALTER TABLE` necesita
  `ACCESS EXCLUSIVE` sobre `users`, y `users` se lee en **cada petición autenticada**
  (`deps.py` busca por `cognito_sub`): si algo tiene la tabla tomada el ALTER espera, y **mientras
  espera, los lectores que llegan después se encolan detrás de él**. Una operación que en PG15 es de
  metadatos —sin reescritura de tabla— se convirtió en diez minutos de autenticación degradada
  - `SET LOCAL lock_timeout = '10s'` y `SET LOCAL statement_timeout = '5min'` al principio del
    `upgrade`. El peor caso pasa de diez minutos de cola a **un fallo de diez segundos que no toca
    nada**, y cuyo error **nombra el bloqueo** — el diagnóstico que la primera vez hubo que ir a
    buscar a mano y ya no estaba
  - **En la migración y no en `deploy.yml`**, a propósito: así viaja con ella y protege también a
    quien la corra a mano para repararla en caliente. Un guardián general en el workflow es buena
    idea y es otro cambio
  - **Verificado de paso que producción es PostgreSQL 15** (`timescale/timescaledb:2.15.1-pg15`).
    Descarta la hipótesis de reescritura de tabla y deja la contención de bloqueo como única
    explicación razonable — que **sigue sin estar probada**: lo que lo probaría (`pg_locks` durante
    el atasco) se perdió al morir el intento. El `lock_timeout` es justamente lo que la probará
  - Se edita la `029` **en sitio** y no se añade una `030`: nunca llegó a aplicarse en ningún
    entorno

## [1.32.0] - 2026-09-21

> ### ⚠️ Etiquetada, pero **nunca llegó a producción**
>
> Su despliegue **no falló: se colgó.** La migración se quedó 9 m 42 s esperando el
> `ACCESS EXCLUSIVE` sobre `users` hasta que el canal SSH se rindió por timeout, y la
> transacción de alembic revirtió entera. Producción siguió en `v1.31.0` con el esquema en
> `028_identidad_esquema`, sin que el contenedor se tocara: las migraciones corren **antes**
> de sustituirlo.
>
> **Lo que esta versión describe se liberó realmente en la `1.32.1`.** Se conserva la sección
> porque el tag existe: es más honesto que un `v1.32.0` publicado no aparezca como versión
> fantasma el día que alguien lo busque en un `/health`.

**Migraciones.** Una: `029_estado_de_usuario`. Cabeza: `028_identidad_esquema` →
`029_estado_de_usuario`.

**Rollback.** Basta redesplegar el tag anterior: la migración es aditiva (expand/contract), así que
el código de `1.31.0` convive con el esquema nuevo — ignora la columna que no conoce. Si además
hiciera falta revertir el esquema, **antes** de desplegar el tag viejo, porque el archivo de la
migración vive en la imagen nueva:

```bash
docker run --rm --network siscom-network --env-file .env \
  siscom-admin-api:latest alembic downgrade 028_identidad_esquema
```

> **Este downgrade no es del todo simétrico, y es deliberado.** Quita `users.status` y su `CHECK`,
> pero **no borra las siete membresías `owner` que el relleno creó**: materializan un rol que esas
> personas ya tienen hoy a través del *fallback* de `is_master`, y borrarlas las dejaría peor que
> antes de la migración. Está fijado con un test para que nadie añada el `DELETE` «por simetría».

**Contrato.** El OpenAPI es **byte-idéntico** al de `v1.31.0`, comparado generando `app.openapi()`
en un *worktree* de cada punto. Es minor y no patch por el cambio de esquema, no por el de contrato:
ningún cliente ve nada distinto.

**Verificación después de desplegar.** Las tres señales del paso 6 de `docs/RELEASE.md`, más los tres
contadores de `docs/runbooks/desplegar-estado-de-usuario.md`. El primero es el que importa: **cuando
dé 0, el *fallback* de `is_master` ya no sostiene a nadie y se puede borrar** — que es lo que
desbloquea la rebanada de código siguiente.

### Added

- **`users.status`** (migración `029_estado_de_usuario`), `text NOT NULL DEFAULT 'ACTIVE'` con `CHECK (status IN ('ACTIVE','INACTIVE'))`. Es la mitad *expand*: ningún modelo la lee todavía. Destraba un fallo **que ya ocurre en producción** — quitar a alguien de una organización borra la membresía pero deja la fila de `users`, así que **volver a invitarlo responde 400 y no hay salida por la API**: no existe endpoint que borre un usuario y no había estado que marcar
  - **Relajar la comprobación no era una opción.** Los índices de la `028` (`uq_users_marca_correo`, `uq_users_correo_marca_por_defecto`) no filtran por estado, así que aunque la aplicación dejara pasar el alta, Postgres la rechaza. La respuesta correcta es **reactivar la fila**, no crear otra — y así se conserva el handle de Cognito, que es inmutable y sigue siendo válido
  - **Sólo dos valores, a propósito.** Añadir `SUSPENDED` o `PENDING` ahora sería sembrar códigos sin semántica acordada, lo mismo que la `027` evitó al no sembrar `self_signup_mode`
  - **Relleno de las membresías `owner` de los masters heredados.** `OrganizationService.get_user_role` tiene un *fallback* (`organization.py:78-81`) que devuelve OWNER a un `is_master` sin membresía — segunda fuente de verdad, y con un fallo propio: **a un master al que le borran la membresía no se le quita el rol**. Para poder borrar ese *fallback* en el release siguiente, quien dependa de él necesita su membresía explícita. Medido contra producción el 20/09: **siete usuarios, los siete sin ningún evento `org_user_removed`** — masters heredados, ninguno removido a propósito
  - El `INSERT` **excluye a quien tenga un `org_user_removed` en `account_events`** aunque hoy eso no deje fuera a nadie: hace la migración auto-correctiva si alguien quita a un master entre la medición y el despliegue. Y su `NOT EXISTS` de membresía **no filtra por rol**, o crearía una segunda fila para quien ya tiene membresía con otro rol y violaría `uq_org_user`
  - **El `downgrade` quita la columna y deja el relleno**, decidido y no olvidado: esas membresías materializan un rol que esas personas ya tienen hoy, y borrarlas las dejaría peor que antes de la migración. Fijado con un test para que un `DELETE` «por simetría» se vea en CI
  - Runbook: `docs/runbooks/desplegar-estado-de-usuario.md`. Contexto y decisiones: §26 del documento de arquitectura
- **Auditoría de dependencias por tiempo** (`.github/workflows/dependency-audit.yml`), **lunes y jueves**, sobre `master` y `develop`. `ci.yml` sólo corre con `push` y `pull_request`, así que **un aviso publicado entre dos PRs deja el repositorio vulnerable sin que nadie lo sepa** — es como se destaparon los dos CVE de `anyio` el 18/09: porque un PR de otra cosa los encontró, no porque nadie estuviera mirando. El mismo hueco existía en `nexus-web-page`, donde llegó a ser de trece días
  - **Sólo se programa el escaneo de dependencias.** Gitleaks y semgrep son función del código y no pueden ponerse rojos solos: correrlos por reloj repetiría el mismo veredicto y enseñaría a ignorar los correos de fallo. CodeQL ya tiene su propio `schedule` y no se toca
  - Corre `pip-audit-scan.sh` y `osv-scan.sh` **tal cual**, para que las listas de riesgos aceptados —el `--ignore-vuln` de `ecdsa` y `osv-scanner.toml`— no se dupliquen aquí y se desincronicen
  - **Lunes y jueves, no diario.** Cron no sabe expresar «cada 72 horas»: `*/3` sobre el día del mes reinicia el contador en cada cambio de mes —del 31 al 1 pasa un día, no tres— y puede caer en fin de semana, que es una alerta que nadie mira hasta el lunes. Con lunes y jueves el hueco máximo son 4 días y siempre cae en día laborable
  - **Revisa sólo la rama por defecto**, no las dos. La primera versión llevaba matriz sobre `master` y `develop`, y **CodeQL la rechazó con dos alertas altas de `cache-poisoning`**: un workflow programado corre con los privilegios de la rama por defecto, así que hacer checkout de `develop` y ejecutar sus `scripts/*.sh` daba a código de una rama menos protegida acceso de escritura a la caché de `master`. Se pierde poco — `develop` ya lo escanea `ci.yml` en cada push y en cada PR, y en el hueco que este workflow viene a tapar `develop` no cambia

## [1.31.0] - 2026-09-18

**Migraciones.** Ninguna. La cabeza sigue en `028_identidad_esquema`, que entró con `1.30.0`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir
en la base ni orden que respetar.

**Orden entre repositorios.** `nexus-web-page v1.16.1` va **antes** que esta release, y ya está
desplegada. Las dos son seguras en cualquier orden, pero sólo así no hay ventana: la web ya sabe
adoptar la sesión nueva que este release empieza a mandar, de modo que cambiar la contraseña no
echa a nadie al login.

**Verificación después de desplegar.** Entrar desde dos navegadores, cambiar la contraseña en uno y
confirmar que el otro se cae. Es la propiedad entera de esta release en treinta segundos — y una
propiedad que hasta hoy no existía en ninguna parte del sistema.

### Security

- **Cambiar o restablecer la contraseña ahora cierra todas las sesiones.** Hasta ahora sólo lo hacía `POST /auth/logout`: `PATCH /auth/password` y `POST /auth/reset-password` cambiaban la credencial y dejaban vivas las sesiones anteriores. Con **refresh tokens de 90 días** en el pool productivo, eso significaba que quien sospechaba que le habían robado la cuenta cambiaba su contraseña y el intruso seguía renovando sesión durante meses — y el único gesto que lo cortaba era un logout, que es justo lo que no hace quien no sabe que lo hackearon
  - La interfaz gana `revocar_sesiones_de(handle)`, la variante **administrativa**: los dos sitios donde importa revocar no tienen access token que ofrecer — el restablecimiento no está autenticado, y el cambio sí lo está pero quien lo pide es a quien no hay que echar
  - **Qué corta y cuándo, sin prometer de más**: el plano de datos al instante (borrar el alcance en Valkey invalida los data tokens ya emitidos), y el de control en cuanto caduque el access token — revocar en el proveedor mata los refresh tokens, pero los access tokens ya emitidos siguen válidos hasta su vencimiento, que en este pool se mide en minutos
  - Se revoca **primero el plano de datos**, igual que en el logout y por la misma razón: si el proveedor fallara, la sesión del mapa ya está cortada
  - **Si la revocación falla, el endpoint lo dice.** La contraseña ya está cambiada a esas alturas, así que responder 200 sería mentir sobre lo que se consiguió: devuelve 500 diciendo que hay que cerrar sesión en los otros dispositivos
- **`PATCH /auth/password` devuelve una sesión nueva**, en campos opcionales que se añaden a su respuesta. La revocación no distingue el dispositivo de quien cambia la contraseña del de nadie, así que sin esto hacer lo correcto te costaba volver a entrar. Se reautentica **después** de revocar —o la sesión nueva caería con las demás— y es *best effort*: si falla, la contraseña ya cambió y las sesiones ya se cortaron, así que se responde igual sin credenciales
- **`anyio` 4.13.0 → 4.14.2** (CVE-2026-63374 y CVE-2026-64847). Llega por `starlette`, `httpx` y `watchfiles`, así que **viaja en la imagen de producción**. Los dos avisos se publicaron después de la última build verde, así que la CI llevaba en rojo sin que nadie tocara el repositorio — el mismo patrón que `nanoid` y `fast-uri` en `nexus-web-page`
  - El primero es el que importa aquí: en conexiones TLS hacia dominios internacionalizados, un atacante que ya haya secuestrado la conexión puede presentar un certificado legítimo de la versión IDNA 2003 del dominio y hacer que valide
  - El segundo bloquea a un *worker* de pool de procesos que escriba demasiado a `stderr`, porque `anyio` no drena esa tubería
  - `pip check` limpio y `pip-audit` deja de reportarlos

## [1.30.1] - 2026-09-11

**Migraciones.** Ninguna. La cabeza sigue en `028_identidad_esquema`, que entró con `1.30.0`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir en
la base ni orden que respetar. Los índices y los `CHECK` que esta release añade a los modelos son
declarativos —los crea `create_all()` en el harness de tests, para que imponga la misma unicidad
por marca que producción—; en producción ya existían desde la `028` y esta release no ejecuta un
solo DDL.

**Antes de desplegar.** Correr los tres contadores del paso 3 de
`docs/runbooks/desplegar-identidad.md`. A partir de esta release, **lo que viaja a Cognito es
`users.external_id` y ya no el correo**, así que si `handle_distinto_del_correo` no da 0 hay filas
que alguien tocó a mano y hay que mirarlas primero. Dieron `0, 0, 0` el 10/09, y desde entonces
ningún código escribe `users.email` ni `users.external_id`.

**Que no cambia para los clientes.** El contrato OpenAPI de esta release es **byte-idéntico** al de
`1.30.0` —generado con `app.openapi()` en las dos ramas y comparado—, y los códigos y textos de
error son los mismos. Importa porque los clientes ramifican sobre ellos: `nexus-web` clasifica por
status y filtra el detalle con una allowlist, e iOS convierte `403` + detalle con «verif» en
`emailNotVerified`.

### Added

- **Interfaz `IdentityProvider` y modelos de la `028`** (Fase 3, rebanada B1; **sin migraciones**). `app/services/identity/` es ahora la frontera con quien verifica contraseñas, y `CognitoIdentityProvider` el único sitio del repositorio con un `boto3.client("cognito-idp")` — antes había tres (`auth.py`, `users.py`, `user_commands.py`), cada uno con su traducción de `ClientError` a `HTTPException` ligeramente distinta de las otras. Nada de Cognito cruza la interfaz: ni `AuthenticationResult`, ni `ChallengeName`, ni `ClientError`; salen `Sesion` y las excepciones de `app/services/identity/errors.py`
  - `User` declara `external_id`, `identity_provider` y `brand_account_id`, y **pierde el `unique=True` de `email`**: la unicidad la hacen los dos índices parciales de la `028`, que la vuelven por marca. `Account` declara `identity_provider` e `idp_config`. Al existir los modelos, **el comparador de deriva empieza a cubrir la `028`** — igual que pasó con la `027`
  - Los endpoints **autentican con el handle de la fila (`external_id`), no con el correo**. Hoy valen lo mismo en toda fila existente —la `028` lo rellenó desde el correo y su trigger lo mantiene—, y es lo que hace que la rebanada B2 sea un cambio de una línea
  - `_handle_por_defecto` en el modelo repite del lado de la aplicación lo que hace el trigger `users_identidad_before`: el harness de tests construye el esquema con `create_all()` y no tiene triggers, así que sin él toda alta reventaría contra el `NOT NULL`
  - **Ninguna respuesta HTTP cambia.** Es un refactor: los códigos y los detalles de `/auth/login`, `/auth/refresh`, `/auth/logout`, `/auth/password`, `/auth/reset-password`, `/auth/verify-email` y `/users/accept-invitation` son los de antes, y hay tests que lo fijan

- **`PATCH /devices/{id}/status` gana un test con un PASETO de servicio firmado de verdad**, más su contraparte negativa (un token con otro rol recibe 401). El test que llegó con `1.29.1` sustituye la dependencia por un `AuthResult` fabricado a mano, así que comprueba qué hace el endpoint con el resultado pero **nunca pasa por `decode_service_token`**: con ese override puesto, cambiar `required_role` en `deps.py` no rompía ningún test y GAC volvía a comerse un 401 en producción. Comprobado rompiendo el rol a propósito — el test nuevo falla, el viejo sigue en verde

### Changed

- **`docs/RELEASE.md` describe el modelo de ramas, que hasta ahora no mencionaba `master` ni una vez.** `develop` es la troncal; `master` es el puntero a producción y se mueve con un **fast-forward desde `develop`**, no con un PR de release. Quedan escritas las dos formas que se probaron antes y por qué dolieron: etiquetar `develop` sin tocar `master` es lo que dejó la rama por defecto 27 commits atrás de producción durante el incidente de septiembre —con CodeQL mirando solo ahí—, y un PR por release cuesta dos rondas de CI, hace chocar el corte del changelog con las ramas de trabajo y deja en `master` un commit de merge que `develop` no tiene
  - Se documenta el camino del **hotfix**: ramificar desde el tag anterior, no desde `develop`. El riesgo no son los conflictos sino arrastrar lo que ya está mergeado sin desplegar — el 9/09 la migración de identidad estuvo a un merge de salir dentro de una release cuya nota decía «migraciones: ninguna»
  - Y una advertencia sobre `nota-de-migracion.py`: **lee el árbol de trabajo, no el tag**. Generarla desde una rama con migraciones sin liberar hace que anuncie migraciones que la release no lleva. Pasó ese mismo día
- **`gac-web/docs/RELEASE.md`** gana el mismo paso de espejo y una sección de dependencias entre repos, con el caso del 9/09: `v1.7.4` exigía `siscom-admin-api v1.29.1` desplegada, y sacar la consola primero habría dado 401 en Asignación con un despliegue en verde

### Fixed

- **`POST /users/accept-invitation` no mandaba el atributo `email` al marcar el correo como verificado en Cognito**, que es justo lo que documenta el test de `verify-email` desde que se escribió («Cognito exige `email` junto a `email_verified`»). Los dos flujos comparten ahora la misma llamada del adaptador, así que el descuadre no puede volver

## [1.30.0] - 2026-09-09

**Migraciones.** `028_identidad_esquema`. Cabeza: `027_tenancy_esquema` → `028_identidad_esquema`.

**Rollback.** Revertir la imagen basta para volver atrás en el código: quitar una restricción no
rompe a la versión anterior, que sigue creando usuarios como siempre. Si además hiciera falta
revertir el esquema, **antes** de desplegar el tag viejo y desde la imagen nueva:

```bash
docker run --rm --network siscom-network --env-file .env \
  siscom-admin-api:latest alembic downgrade 027_tenancy_esquema
```

⚠️ **Ese `downgrade` puede abortar a propósito**, y es la diferencia con todas las releases
anteriores: repone `users_email_key` —la unicidad global de correo— y si para entonces dos marcas
ya comparten uno, esa unicidad ya no es cierta. La migración lo detecta y aborta con el recuento
en el mensaje en vez de dejar la base a medias. **La ventana de reversión segura no llega hasta el
release siguiente: llega hasta el primer correo duplicado entre marcas**, que no puede existir
mientras la rebanada B no salga y ningún partner tenga dominio.

### Added

- **Fase 3, rebanada A — el esquema de identidad** (`028_identidad_esquema`). Es la mitad *expand* del expand/contract: ningún modelo, endpoint ni servicio conoce todavía estas columnas, y el código que las usa sale en el release siguiente
  - `users.external_id` (`NOT NULL`) — el handle opaco ante el proveedor: el `Username` de Cognito. Correo para los usuarios que ya existen, cuyo username es inmutable; UUID para los que cree la rebanada B. **No reemplaza a `cognito_sub`**: uno es con qué se autentica, el otro es qué sujeto afirma el token, que es lo que compara `deps.py`. Ninguno se deduce del otro
  - `users.brand_account_id` (FK a `accounts`, `ON DELETE RESTRICT`) — la marca dueña de la credencial. **`NULL` no es «sin marca», es la marca por defecto**: la que se sirve a cualquier `Host` que no resuelva a un dominio verificado, y hoy son todos los usuarios. Rellenarlo con la raíz de la cuenta de cada quien sería la traducción mecánica y estaría mal — los ataría a una marca sin dominio por el que entrar, y rompería su login cuando `/auth/login` empiece a filtrar por marca
  - `users.identity_provider`, `accounts.identity_provider` y `accounts.idp_config`, con `CHECK` sobre la lista de proveedores que el código sabe manejar. El enrutamiento va **por cuenta y no por variable de entorno**: si fuera global, mover a un partner enterprise a WorkOS obligaría a mover a todos (§5, regla 2). `idp_config` lleva configuración, nunca credenciales
  - **Se quita `users_email_key`, la unicidad global de correo.** Es el único cambio no aditivo de la migración y el punto entero de la fase: dos personas distintas, una en cada marca, con el mismo correo. Que Cognito lo permite está verificado contra el pool productivo por ejecución, no deducido — la premisa contraria, sostenida un mes, era sobre lo que hace la aplicación y no sobre lo que impone el proveedor
  - En su lugar, **dos índices únicos parciales** que se reparten la tabla: `(brand_account_id, email)` donde la marca está puesta y `(email)` donde es `NULL`. Uno solo dejaría a todo el padrón actual sin unicidad de correo, en silencio, porque en Postgres dos `NULL` nunca chocan. Se crean **antes** de quitar la restricción, así que no hay ni un instante sin cobertura. `NULLS NOT DISTINCT` haría lo mismo en un objeto, pero exige Postgres 15+ y la versión de producción no está verificada desde el repositorio
  - **Un trigger sostiene la ventana entre los dos releases**: rellena `external_id` con el correo cuando el alta viene sin él, que es exactamente lo que el código viejo acaba de hacer contra Cognito. No pisa un valor explícito —la rebanada B escribe UUID y gana— y no sigue los cambios de correo, porque el username de Cognito es inmutable. Se borra en la migración *contract*
  - [ADR-007](docs/architecture/adr/007-identidad-por-marca-y-handle-opaco.md) y `docs/runbooks/desplegar-identidad.md`. El runbook trae la comprobación contra el pool —que el username de todo usuario existente sea su correo—, **corrida el 9/09: 24 de 24 personas coinciden exacto**. El único descuadre es una cuenta de servicio interna sin correo, aceptada a sabiendas. No bloquea el despliegue: quien pueda entrar hoy tiene username == correo, porque el login pasa el correo como username y el pool no lo tiene como *alias attribute*. Sí hay que tenerla cerrada **antes de la rebanada B**, que es cuando el handle empieza a usarse
  - `tests/test_identidad_esquema.py` (24 pruebas) sobre la base desechable con el esquema productivo, y no sobre `create_all()`: el harness normal seguiría creando la unicidad global de correo que esta migración quita, así que un test escrito ahí probaría lo contrario de lo que hay en producción
  - **La reversión puede ser imposible, a propósito.** El `downgrade` repone `users_email_key`, y si para entonces dos marcas ya comparten un correo, aborta con el recuento en el mensaje en vez de dejar la base a medias. La ventana de reversión segura no llega hasta el release siguiente: llega hasta el primer correo duplicado

## [1.29.1] - 2026-09-09

**Migraciones.** Ninguna. La cabeza sigue en `027_tenancy_esquema`, que entró con `1.28.0`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir
en la base ni orden que respetar.

### Fixed

- `PATCH /devices/{id}/status` acepta el token PASETO de GAC (`service=gac`, `role=GAC_ADMIN`), no solo Cognito. GAC no tiene usuario Cognito en este servicio: sin este cambio, mover un dispositivo por la puerta que valida transiciones, escribe `unit_devices` y publica Kafka devolvía 401. `performed_by` queda nulo cuando autentica el servicio, y el evento anota el rol.


## [1.29.0] - 2026-09-08

**Migraciones.** Ninguna. La cabeza sigue en `027_tenancy_esquema`, que entró con `1.28.0`.

**Rollback.** Redesplegar el tag anterior: no toca el esquema, así que no hay nada que revertir
en la base ni orden que respetar.

### Added

- **Fase 2, rebanada B — el código de tenancy.** Modelos SQLModel encima de lo que creó la migración `027`, resolución de capabilities comerciales con techo descendente, y `GET /tenant-config`. **No trae migraciones**: es la mitad *contract* del expand/contract, código que empieza a usar columnas que llevan días en producción
  - `app/models/tenancy.py` (`TenantDomain`, `TenantBranding`), `AccountCapability` en `capability.py` junto a sus hermanas, y `Account` gana `parent_account_id`, `account_type` y `account_path`
  - **Al existir los modelos, el comparador de deriva empieza por fin a cubrir la `027`.** Verificado: 63 tablas revisadas, sin deriva
  - **`account_path` lo siguen manteniendo los triggers.** El modelo lo declara para poder leerlo, pero escribirlo desde la aplicación no tiene efecto: el trigger `BEFORE` lo recalcula desde el camino del padre. Está dicho en el módulo y en los tests, porque el harness normal construye el esquema con `create_all()` y ahí **no hay triggers** — de esos tests no se puede concluir que escribirlo a mano funcione

- **`app/services/account_capabilities.py` — el techo descendente.** Camina el `account_path` de la raíz a la hoja: `min` para enteros, `AND` para booleanos. Mero Mero no puede darle a Empresa 500 más de lo que Geminis le dio a Mero Mero, y eso es lo que hace delegable la reventa (§4)
  - **Sin fila no significa cero, significa que no restringe.** Es §17 —«vacío no es sin límite»— en el sitio donde más daño haría: si «sin fila» fuera cero, el sistema denegaría todo hasta configurar cada cuenta una por una; si fuera «sin límite», un descendiente sin fila escaparía del techo de su ancestro
  - **El valor por defecto no entra en el plegado**, solo se usa cuando no hay ninguna fila en todo el camino. Si entrara, conceder 5 000 subcuentas daría `min(default, 5000)` = 0 y el permiso otorgado no serviría de nada
  - `limitado_por` dice **qué cuenta impone el techo**, comparando el valor propio contra el efectivo en vez del orden en que se plegaron: con `A(5) → B(10) → C(3)` quien manda es C, y atribuir el recorte al de A sobre B sería una explicación falsa
  - En `text` no hay techo —un texto no tiene orden— y gana el más cercano a la hoja. Queda documentado con un test para que, cuando se definan los modos de `self_signup_mode`, la decisión sea consciente
  - `validar_limite` trata el **0 como cero**, al revés que el servicio de organización, donde `<= 0` es «ilimitado». Es deliberado: los defaults de aquí valen 0 para que una cuenta sin permiso explícito no pueda revender ni reclamar dominios

- **`GET /tenant-config`** — qué marca corresponde al `Host` de la petición. Público y sin autenticación por diseño: lo consume el `hooks.server.js` de nexus-web-page antes de que exista sesión, para que el primer HTML salga ya con la marca correcta y no con la de Geminis durante 200–800 ms — que es además lo que arruina el unfurl de WhatsApp, donde el crawler no ejecuta JavaScript
  - **El Host resuelve apariencia y nunca autoriza.** Por ahí no sale un solo dato de cliente, **ni siquiera el `account_id`** de la marca: el endpoint es enumerable por diseño y ese id es el que después aparece en el predicado de aislamiento. Hay un test que lo fija
  - Solo sirve dominios `VERIFIED`. Uno en `PENDING` lo puede reclamar cualquiera hasta que demuestre control por DNS, y servir su marca antes permitiría suplantar a un partner apuntando un CNAME
  - Un Host desconocido responde **200 con la marca genérica**, no 404: el fallo más probable —un dominio recién dado de alta— dejaría si no la aplicación sin pintar en vez de pintarla neutra
  - `Vary: Host` además de `Cache-Control`. Sin él una caché intermedia serviría la marca de un partner a otro

### Fixed

- **`OrganizationCapability.is_expired()` lanzaba `TypeError` con cualquier override que tuviera fecha de caducidad.** `expires_at` es `TIMESTAMP WITH TIME ZONE` —la columna la añadió la migración `026`— y `utcnow()` devuelve naive a propósito, así que compararlas sin normalizar da `can't compare offset-naive and offset-aware datetimes`. Está en el **camino central de resolución de capabilities**: la petición entera reventaba. Se salvaba solo porque la columna es del 7/09 y todavía no hay filas que la usen
  - Es **el mismo fallo que tenía `Subscription.is_active()`**, y se arregla igual, con `as_naive_utc()` en la frontera de comparación
  - **Por qué los tests no lo veían**: `test_organization_capability_is_expired` construye la fecha en Python, donde sale naive, así que pasaba en verde mientras el código reventaba con un valor real leído de Postgres. Es la lección de §20 en pequeño — un test que no puede fallar por la razón por la que falla producción no informa de nada. Se añade el caso *aware*
  - Lo encontró un test de la rebanada B al copiar ese mismo `is_expired()` para `AccountCapability`


- **CodeQL pasa a advanced setup y cubre `develop`** (`.github/workflows/codeql.yml`). El default setup analiza únicamente la rama por defecto y los PRs que la apuntan, y en este repositorio el trabajo real pasa por `develop` — los tags `v1.27.0` y `v1.27.1` se cortaron directamente sobre esa rama, así que fue código desplegado a producción sin que CodeQL lo hubiera mirado nunca. El workflow reproduce la configuración que ya había (lenguajes `actions` y `python`, suite `default`, threat model `remote`, corrida semanal); lo único que cambia es que ahora corre en las mismas ramas que `ci.yml`
  - El caso que lo destapó: la fuga de `/health` entró en `1.27.0` el 5/09 y se marcó el 7/09, al abrir el primer PR contra `master` desde entonces. Esos dos días son el hueco
  - Los demás escáneres —Gitleaks, Semgrep, pip-audit y OSV— **ya cubrían las dos ramas** vía `ci.yml`. Lo que faltaba en `develop` era el análisis de flujo de datos de CodeQL, que es justo el que encontró la fuga: Semgrep no la marcó
  - **Requiere desactivar el default setup antes de mergear**, porque los dos modos no conviven: con el default activo, este workflow falla

### Security

- **Registro de riesgos aceptados en `docs/security/threat-model.md`.** La excepción de `ecdsa` (`GHSA-wj6h-64fc-37mp` / `CVE-2024-23342` / `PYSEC-2026-1325` — Minerva, sin versión corregida) estaba repartida entre `osv-scanner.toml` y `scripts/pip-audit-scan.sh`, y Dependabot no la conocía: la misma decisión, tomada dos veces, seguía apareciendo como alerta alta sin atender. Ahora hay un solo registro con el razonamiento, los tres sitios donde vive la excepción y **la condición que la invalidaría** — que se firme con ECDSA o se acepte ES256 en `jwt.decode`
  - No aplica a este servicio: Minerva ataca el *firmado* ECDSA sobre P-256, y `app/core/security.py` hace una sola llamada, `jwt.decode(..., algorithms=["RS256"])`. RS256 es RSA
  - Lo que cerraría el asunto de raíz es quitar `python-jose` —`PyJWT` + `cryptography` verifica RS256 sin arrastrar `ecdsa`—, pero toca el camino de verificación de tokens y merece su propio PR

## [1.28.0] - 2026-09-07

**Migraciones.** Trae una: `027_tenancy_esquema`. Cabeza `026_reconciliacion` → `027_tenancy_esquema`.

**Rollback.** Revertir la imagen basta: la migración es aditiva (expand/contract), así que el código
anterior convive con el esquema nuevo e ignora lo que no conoce. Para revertir también el esquema hay
que hacerlo **antes** de desplegar el tag viejo, porque el archivo de la migración vive en la imagen
nueva: `alembic downgrade 026_reconciliacion`. Sin ese paso, desplegar un tag anterior falla con
`Can't locate revision identified by '027_tenancy_esquema'`. El downgrade **borra** lo que la 027
creó —es seguro poco después de liberar y deja de serlo en cuanto entre dato nuevo— y no revierte las
definiciones de capability ya referenciadas (ver `docs/runbooks/desplegar-tenancy.md`).

### Added

- **Esquema de tenancy — Fase 2, rebanada A** (migración `027_tenancy_esquema`). Árbol de cuentas con `parent_account_id` y `account_path` (`uuid[]` + índice GIN), `accounts.account_type` (`PLATFORM`/`RESELLER`/`CUSTOMER`), y las tablas `account_capabilities`, `tenant_domains` y `tenant_branding`. Aditiva pura: **ningún modelo, endpoint ni servicio la conoce todavía**, así que puede desplegarse sin que cambie nada visible, o quedarse mergeada sin desplegar. Es la mitad *expand* del expand/contract; la rebanada B —modelos, resolución de capabilities con techo descendente y `GET /tenant-config`— va en el release siguiente
  - **Sin prerrequisitos de despliegue**: `alembic upgrade head` y ya. Ni extensiones, ni privilegios que `siscom_migrator` no tenga, ni un paso manual previo por parte de nadie
  - **`account_path` lo mantienen dos triggers, no la aplicación.** Ese camino es el predicado de aislamiento entre clientes: un invariante del que depende quién ve los datos de quién no puede vivir en una capa que se salta con un `INSERT` manual o un script de soporte. El trigger `BEFORE` construye el camino desde el del padre y rechaza ciclos y profundidad > 5; el `AFTER` propaga a los descendientes cuando se mueve una rama
  - **`ck_accounts_camino_termina_en_si_misma`** ancla el invariante: `@>` casa un elemento en cualquier posición —que es lo que se quiere para pertenencia al subárbol— pero eso solo vale mientras el array sea de verdad la cadena de ancestros, y un id suelto ahí sería un falso positivo en una comprobación de autorización. La restricción no es redundante con el trigger: sobrevive a una restauración, a una carga con `session_replication_role = replica` y a un `DISABLE TRIGGER`
  - `tenant_domains.hostname` es `UNIQUE` **global**, no por cuenta: si dos marcas reclaman el mismo `Host`, quien resuelve tiene que elegir, y esa es una decisión que no debería existir. Se guarda en minúsculas por restricción, para que la búsqueda sea una igualdad indexable y no un `lower()`
  - `account_capabilities` lleva `UNIQUE (account_id, capability_id)` y un `CHECK` de un solo valor. `organization_capabilities` no tiene ninguno de los dos, y por eso admite hoy dos overrides que se contradicen
  - Las cuentas existentes quedan todas como raíz con `account_type = 'CUSTOMER'`. **Cuál es la cuenta `PLATFORM` de Geminis es una decisión de negocio y la toma la rebanada B.** `self_signup_mode` no se siembra: sus modos y sus defensas siguen sin acordarse

- **ADR-006 — el camino materializado va en `uuid[]`, no en `ltree`**, que es lo que decía §3 del documento de arquitectura. Se midió sobre un árbol con la forma del negocio real (44 041 cuentas, 480 000 unidades): en la consulta que de verdad se ejecuta —el join contra la tabla grande— las dos codificaciones **empatan** (16.4 ms contra 15.8 ms), así que el rendimiento no decide. Lo que sí mide algo es el recursivo sobre `parent_id`: 3 210 buffers contra 6, que es lo que justifica materializar el camino
  - Deciden tres cosas que no son rendimiento: `CREATE EXTENSION ltree` exige `CREATE` sobre la base y `siscom_migrator` solo tiene `CONNECT` (comprobado contra un rol acotado igual que el productivo); una etiqueta de `ltree` no admite guiones, así que el UUID entra codificado y hay que reconstruirlo en cada consulta, cada log y cada sesión de soporte; y la política RLS que §3 declara como destino necesita con `uuid[]` un solo id del actor en vez del camino entero serializado en un GUC
  - De regalo: índice de 3.4 MB en vez de 14 MB, `ARRAY(PGUUID)` nativo en SQLAlchemy en vez de un `TypeDecorator` propio, y se acabó el `SAWarning: Did not recognize type 'ltree'` del comparador de deriva

- **`tests/test_tenancy_esquema.py` — 38 pruebas sobre esquema sin modelos.** Las dos redes habituales no alcanzan a la rebanada A: el harness construye la base con `create_all()`, así que solo conoce lo que algún modelo declara; y el comparador de deriva mira en una sola dirección, así que de la `027` solo comprueba que aplique. Este módulo levanta una base desechable con el snapshot productivo más `alembic upgrade head` y ejercita los triggers con datos: caminos, ancestros, reparentado con nietos, ciclos, profundidad, y cada restricción de las tres tablas nuevas. Incluye el `downgrade` y la vuelta a subir
  - Las dos capas de defensa del camino se prueban por separado, y la primera se descubrió al escribir la segunda: con el trigger activo, escribir `account_path` a mano **no falla** —se recalcula y se ignora—, así que la restricción solo se puede ejercitar desactivando el trigger, que es exactamente el escenario para el que existe
  - `tests/esquema_desechable.py` recoge la maquinaria de la base desechable, que antes vivía dentro de `scripts/verificar-deriva.py`. El script pasa a usarla; su comportamiento no cambia

- `docs/runbooks/desplegar-tenancy.md` — qué añade la migración, las tres comprobaciones de después, y qué no revierte el rollback (las definiciones de capability ya referenciadas)

- **Comprobación de deriva entre migraciones y modelos en CI** (`scripts/verificar-deriva.py` + `tests/schema/`). Parte del snapshot del esquema **productivo**, lo stampea, corre `alembic upgrade head` y compara el resultado contra `SQLModel.metadata`. Falla el PR si algo no cuadra.
  - **No se puede hacer con `create_all()`**: comparar la metadata contra una base construida desde esa misma metadata es tautológico y siempre sale vacío. Solo dice algo cuando el esquema viene de otro sitio
  - El snapshot corresponde a `025_device_and_unit_refs`, **antes** de la `026`, para que `upgrade head` ejecute migraciones de verdad en vez de ser un no-op
  - Verificado que sabe fallar: con una columna inventada en un modelo devuelve código 1 y la nombra; sin deriva, 0
  - `tests/schema/README.md` documenta las cinco limitaciones del snapshot —viene de un export gráfico, no de `pg_dump`— y cómo refrescarlo


### Removed

- **`device_services` y todo lo que colgaba de él.** La migración `006` borra esa tabla a propósito y producción no la tiene: aquí producción tenía razón y lo que sobraba era el código. Verificado antes de borrar que **ningún cliente lo usa** — se buscaron las cuatro rutas (`v1/services`, `/services/active`, `/services/confirm-payment`, `/services/{id}/cancel`) en `nexus-web-page`, `geminis-labs-web-page`, `gac-web`, `apple/INexus` y `android`: cero coincidencias en los cinco.
  - Fuera: `endpoints/services.py` (4 rutas legacy, el propio archivo se declaraba "⚠️ NO USAR"), `models/device_service.py`, `schemas/device_service.py`, `services/billing.py` y `services/device_activation.py` (solo alcanzables desde `services.py`), y `services/subscriptions.py` completo — sus cinco funciones tenían **cero llamadores**
  - Fuera también sus tres tests y la prueba de humo de `/services/active` en `test_auth.py`
  - Limpiadas las relaciones en `models/plan.py` y `models/device.py`, los exports de ambos `__init__.py`, y el `include_router` de `api/v1/router.py`
  - **No se tocan las migraciones `006` ni `026`**: son historia
  - `mobility_devices.py` y `mobility_device_service.py` **no** se tocan: `MobilityDeviceService` es otra clase

### Changed

- **Los tests corren contra PostgreSQL real, no contra SQLite.** `tests/conftest.py` levantaba SQLite en memoria y construía el esquema con `SQLModel.metadata.create_all()` bajo un parche (`_patch_metadata`) que borraba los `server_default`, sustituía `UUID`/`ARRAY`/`INET`/`JSONB` por `Text` y aplanaba `table.schema`. La batería no podía fallar por casi ninguna de las razones por las que falla producción. Lo que el cambio destapó de inmediato:
  - **`create_all()` no es una definición completa del esquema.** Los tipos ENUM de `app/core/pg_enums.py` llevan `create_type=False` —los crea el SQL crudo de la migración `023`— así que sin ellos falla con `type "payment_gateway" does not exist`. El fixture los crea derivándolos del propio módulo para que no puedan divergir.
  - **Hay tablas fuera de `public`**: `api_platform.*`. El parche las renombraba a `api_platform_api_alerts` en `public`, así que se probaban contra una tabla que el código de producción nunca toca.
  - Los tres `if dialect != postgresql` del código de producción desaparecen. El más relevante: `app/db/locks.py` hacía `return` temprano, de modo que **el lock consultivo que impide el doble cobro era un no-op declarado bajo test** y tenía cobertura cero.
  - Aislamiento por test: transacción externa revertida al terminar, con `join_transaction_mode="create_savepoint"` para que los `commit()` de fixtures y código se traduzcan a SAVEPOINTs. Antes se hacían `create_all` + `drop_all` de 73 tablas **por cada test**.
  - Los seis tests que fallaron al cambiar de motor: tres eran el bug de `is_active()` de arriba; dos insertaban un `Command` sin que existiera su `Device` —SQLite no aplica claves foráneas, y sin `relationship` declarada SQLAlchemy no ordena los `INSERT`—; uno afirmaba un orden de claves que JSONB no preserva (las normaliza por longitud y bytes). Ninguno de los tres últimos es bug de producción, pero los tres fijaban suposiciones falsas
  - `ci.yml` levanta un servicio `postgres:15`; el harness local es `docker-compose.db.yml`. Se eliminan `tests/sqlite_dialect.py` y `tests/test_sqlite_dialect.py`.

### Security

- **`/health` deja de devolver el error de conexión de la base en el cuerpo.** `check_database()` devuelve `str(exc)` de SQLAlchemy, y un `OperationalError` real trae el host, la IP, el puerto y el usuario de la conexión —`connection to server at "siscom-db" (172.18.0.4), port 5432 failed: FATAL: password authentication failed for user "siscom"`—. `/health` no exige autenticación y el origen del ALB sigue abierto, así que una base caída se convertía en un mapa de la infraestructura para quien sondeara el endpoint. Ahora el cuerpo dice `"database unreachable"` y el error real queda en el log de `check_database()`, que es donde hace falta para diagnosticar. Detectado por CodeQL (`py/stack-trace-exposure`) en el PR #64
  - **No es una regresión de esta versión**: entró con `/health` en `1.27.0` y lleva desplegado desde el 5/09. La alerta aparece ahora porque el diff contra `master` lo incluye por primera vez
  - El despliegue no se entera: `deploy.yml` solo comprueba `"database": "ok"`, nunca el detalle
  - El test de la base caída pasa a afirmar lo contrario de lo que afirmaba: en vez de exigir que el detalle sea el error, exige que host, IP, puerto y driver **no** aparezcan en la respuesta

## [1.27.1] - 2026-09-07

### Fixed

- **El `set -eo pipefail` del despliegue rompía las comprobaciones que endurecía.** `docker ps | grep -q NOMBRE`: `grep -q` sale al primer match, el productor recibe `SIGPIPE` y termina con 141, y `pipefail` da el pipeline por fallido **aunque `grep` haya encontrado lo que buscaba**. En el despliegue de `v1.27.0` el contenedor levantó bien (`Up 5 seconds`) y el script lo dio por caído, revirtiendo la imagen sin necesidad. Nueve comprobaciones tenían esa forma; ahora usan `docker ps -q --filter "name=^X$"` y here-strings (`<<<`) en vez de pipes, y están probadas contra contenedores reales con `pipefail` activo, no solo con `bash -n`

## [1.27.0] - 2026-09-06

Reconciliación del esquema de producción con la cadena de migraciones, y el mecanismo que mantuvo esa divergencia invisible.

### Added

- Deuda de migraciones — diagnóstico, harness y protecciones (no incluye la reconciliación en sí):
  - `docker-compose.db.yml` + `scripts/db-local.sh`: Postgres local con la misma imagen que producción (`timescale/timescaledb:2.15.1-pg15`) para probar migraciones y DDL antes de tocar producción. Incluye `restore` de un dump productivo y `anonymize`. Es prerrequisito de la Fase 2: `ltree` y los índices GIST de `account_path` no se pueden probar en SQLite, que es contra lo que corren hoy los tests
  - `scripts/alembic-probe.py`: sonda **de solo lectura** que, para cada revisión, comprueba si su efecto ya está presente en el esquema vivo, y dice si el historial es reconciliable con un solo `alembic stamp` o necesita una migración de línea base. Es el paso que falta correr contra producción
  - `tests/test_migrations_chain.py`: integridad de la cadena en cada PR — cabeza única, base única, sin huérfanos ni ciclos, todas las revisiones alcanzables desde la cabeza, `downgrade()` con cuerpo real, y prefijo de fichero coherente con el orden de la cadena. Antes nada en CI miraba las migraciones
  - `DB_MIGRATION_USER` / `DB_MIGRATION_PASSWORD`: credencial de migraciones separada de la de runtime, que solo tiene DML. Alembic la usa cuando existe y cae a `DB_USER` cuando no, así que no rompe el despliegue actual
  - `docs/runbooks/reconciliar-historial-alembic.md`: el diagnóstico medido y el procedimiento

### Fixed

- **Reconciliación del esquema (migración `026`).** Medida contra el DDL de producción del 5-6 de septiembre, no deducida. La sonda dio 21 de 25 revisiones presentes con huecos en `004`, `021`, `022` y `024`: no monótono, así que ningún `alembic stamp` único deja el historial correcto. Repara, con endpoints vivos afectados:
  - `api_idempotency_requests` (mig. `021`) — `POST /payment-intent` inserta ahí la reserva de idempotencia antes de llamar a Stripe. Sin la tabla, el endpoint de cobro falla
  - `account_tax_profiles` (mig. `024`) — timbrado CFDI
  - `plan_products` — la usa `internal/plans.py` con un `JOIN`; no la crea ninguna migración, estaba solo en `initdb/02_schema.sql`
  - Siete columnas: `subscriptions.grace_until` y `renewal_last_error`, `invitations.role`, `organization_capabilities.reason` y `expires_at`, `order_items.created_at`, `trip_events.value`
  - `gateway_event_status += 'processing'`
  - **Es idempotente objeto por objeto, no por migración**: la `022` está *parcialmente* aplicada (tiene `dunning_last_attempt` y `dunning_next_attempt`, le faltan las otras dos), así que reejecutarla entera fallaría
  - No toca `device_services` —la mig. `006` la borra a propósito y el sobrante es el modelo— ni `unified_sim_profiles`, que sí existe en producción
  - Ensayada contra una réplica del esquema productivo: aplica, revierte, reaplica, y es no-op sobre un esquema ya reparado
- `docs/RELEASE.md` decía que revertir una liberación era redesplegar el tag anterior. **Eso falla cuando la liberación trae una migración**: alembic aborta con `Can't locate revision identified by ...` porque esa revisión no existe en la historia del código viejo. Ahora documenta los dos pasos reales, en orden, y aclara que el primero —revertir la imagen— basta casi siempre, porque las migraciones son aditivas por política (expand/contract)
- `scripts/nota-de-migracion.py`: genera la nota de migración y rollback de una liberación —qué revisiones añade y el `downgrade` exacto— derivándola del repositorio, para que no pueda envejecer. La plantilla de PR la pide como obligatoria, aunque sea para decir que no hay migraciones
- `scripts/alembic-probe.py` buscaba en `public` tablas que las migraciones `016`–`019` crean en los esquemas `team` y `mobility`, así que daba cuatro revisiones por ausentes cuando sí estaban aplicadas. El veredicto real es 21/25, no 17/25

### Changed

- `deploy.yml` propaga `DB_MIGRATION_USER` (variable) y `DB_MIGRATION_PASSWORD` (secret) en los tres sitios que hacen falta: el bloque `env:`, la lista `envs:` del `ssh-action` —el que se olvida— y el heredoc del `.env`. Anuncia en el log con qué usuario va a migrar, y aborta si el usuario está definido pero la contraseña sale vacía, que es el síntoma de haberla guardado como variable en vez de como secret
- `/health` consulta la base de datos y expone `schema_revision` (la revisión de alembic aplicada, o `null` si `alembic_version` no existe). Devuelve **503** cuando la base no responde. Antes era un diccionario estático: el healthcheck de Docker y el bucle de espera del despliegue daban verde con la base inservible
- `deploy.yml` — `set -eo pipefail` en los dos scripts remotos: sin él, un paso que fallaba no abortaba el despliegue, que terminaba imprimiendo "completado exitosamente". Además:
  - las migraciones corren **antes** de tocar el contenedor en marcha y abortan el despliegue si fallan, dejando el servicio anterior sirviendo intacto
  - la imagen anterior se etiqueta `:rollback` y se restaura si el contenedor nuevo no levanta o no llega a *healthy*
  - se registra la revisión de esquema antes y después de migrar
  - la verificación del endpoint `/health` deja de ser un *warning* y aborta el despliegue

## [1.26.0] - 2026-09-04

### Added

- Control plane de notificaciones: la API publica a Kafka **después del commit** cuando cambia una asignación unidad-dispositivo, un grant `user_units` o un token push. Tópicos nuevos: `KAFKA_UNIT_DEVICES_UPDATES_TOPIC` (`unit-devices-updates`) y `KAFKA_USER_UNITS_UPDATES_TOPIC` (`user-units-updates`). Cubre `POST/DELETE` de `/user-units`, `/units/{id}/users`, `/units/{id}/device`, `/unit-devices`, `PATCH /devices/{imei}/status` (asignado/devuelto) y register/deactivate de `/user-devices`

## [1.25.0] - 2026-09-03

### Added

- Fase 1 — aislamiento del plano de datos:
  - `devices.device_ref` y `units.unit_ref`: identificadores opacos (UUIDv4) para direccionar dispositivos y unidades sin exponer el IMEI. `device_id` **es** el IMEI (lo renombró la migración 005), así que hoy acaba en los logs de acceso de uvicorn y del ALB y en cabeceras `Referer`. Las columnas se añaden; `device_id` y `units.id` siguen existiendo y funcionando (migración `025`)
  - `app/utils/data_token.py`: emisión de data tokens PASETO **v4.public** (Ed25519). admin-api firma, siscom-api solo verifica — asimétrico a propósito: con v4.local el verificador también podría firmar
  - `app/services/scope_store.py`: el alcance se materializa en Valkey (`dt:scope:<ref>`), con TTL por encima del token. Las claves del índice de revocación por propietario se derivan por HMAC, de modo que Valkey nunca revela de quién es un alcance
  - `POST /auth/data-token` y data token adjunto al login. El plano de datos no puede impedir iniciar sesión: sin Valkey el login sigue funcionando y el cliente reintenta contra ese endpoint
  - Autorización temporal: el alcance lleva ventanas `[from, to)`; una petición parcialmente cubierta se recorta al rango autorizado en vez de rechazarse, y `to: null` significa ventana abierta (datos en vivo autorizados)
  - Revocación: `DELETE /units/{id}/share-location` invalida los enlaces emitidos con el formato nuevo
  - ADR-005 documenta el diseño y la secuencia de despliegue

## [1.24.0] - 2026-08-25

### Added

- Cotización en servidor para los cobros de Stripe: el importe deja de venir del cliente y se calcula en el backend (PR #45)
- Idempotencia de peticiones (`app/services/idempotency_service.py`, migración `021_api_idempotency`) para que un reintento de cobro no genere un segundo cargo (PR #45)
- Servicio de renovaciones de suscripción (`app/services/renewal_service.py`, migración `022_subscription_renewal`) (PR #45)
- Comprobante interno en PDF (`app/services/receipt_pdf.py`, `app/services/invoice_numbering.py`) (PR #45)
- Perfiles fiscales por cuenta (migración `024_account_tax_profiles`) y CFDI emitido **a petición**, no en cada cobro (PR #45)
- `app/services/money.py` y `app/db/locks.py`; esquema de métodos de pago reestructurado (migración `023_payment_methods_schema`) (PR #45)
- Guía `docs/guides/pagos-flujo-completo.md` (PR #45)

### Changed

- Stripe y Facturapi pasan a ser **opcionales**: sin claves en el ambiente el servicio arranca igual y esas integraciones quedan inactivas (PR #45)

## [1.23.1] - 2026-08-08

### Fixed

- `ALLOWED_ORIGINS` en formato CSV ya no rompe el arranque. El campo estaba declarado como `list[str]`, así que `EnvSettingsSource` corría `json.loads` sobre el valor crudo antes de que se ejecutara el validador `parse_allowed_origins`: cualquier CSV —o una cadena vacía— reventaba con `SettingsError` y tiraba el contenedor. Ahora se anota como `Annotated[list[str], NoDecode]` y el validador existente recibe el string sin tocar (PR #38)
- Guía de deploy: las variables de GitHub viven en el environment `test`, no a nivel repositorio. Una variable creada en el scope equivocado se ignora en silencio, porque las de environment tienen precedencia (PR #38)

### Added

- `tests/test_config.py`: cobertura del parseo de `ALLOWED_ORIGINS` desde variables de entorno — CSV, JSON array, espacios, slash final, duplicados, valores en blanco, JSON malformado y el default (PR #38)
- Troubleshooting del `SettingsError` de `ALLOWED_ORIGINS` y del scope de variables en `docs/guides/github-actions-deployment.md` (PR #38)

### Changed

- `pydantic-settings` 2.1.0 → 2.15.0. `NoDecode` se agregó en 2.3.0; el pin previo era de diciembre 2023, 14 minors atrás de `pydantic==2.12.5` (PR #38)

## [1.23.2] - 2026-08-09

### Fixed

- `KAFKA_TEAM_RULES_TOPIC` ya llega al contenedor. La variable estaba declarada en `app/core/config.py` y `TeamRulesKafkaProducer` la leía vía `settings`, pero no se propagaba en ningún compose ni en `deploy.yml`: el topic de teams era en la práctica un hardcode y no se podía cambiar sin reconstruir la imagen, a diferencia de los otros cuatro topics de Kafka. Se añade a `.env.example`, ambos compose y a las tres apariciones de `deploy.yml` —bloque `env`, lista `envs:` del `ssh-action` y el heredoc que escribe el `.env` remoto— (PR #40)

## [1.23.3] - 2026-08-10

### Fixed

- `POST /auth/verify-email` ya no devuelve 500 cuando el usuario ya existe en Cognito. Esa rama llamaba a `admin_update_user_attributes` solo con `email_verified`, y Cognito exige que `email` viaje en la misma llamada: la excepción `InvalidParameterException` dejaba el correo sin verificar. Se incluye `email` junto a `email_verified` (PR #42)
