"""Revocación de data tokens de sesión, disparada por el ORM y no por cada endpoint.

POR QUÉ AQUÍ
============
Emitir ya no revoca (D1 del plan de data token y versiones): los tokens viven
≤10 minutos y dos emisiones seguidas del mismo usuario —una pestaña y el
móvil, o dos refresh que se cruzan— no deben matarse entre sí. A cambio, todo
lo que **estrecha** el alcance de alguien tiene que revocar sus tokens vivos.

La auditoría del 06/11/2026 encontró que sólo cuatro de los catorce caminos que
estrechan permisos lo hacían, cada uno con su llamada a mano. Por eso esto
sigue el mismo patrón que `app/services/messaging/control_plane.py`: se engancha
a toda sesión del ORM y mira las tablas de las que sale el alcance
(`access_control.accessible_refs`), venga la escritura del endpoint que venga,
incluidos los internos que usa GAC.

QUÉ ESTRECHA
============
- `users.status` deja de ser `ACTIVE` → ese usuario.
- Una membresía se borra, deja de ser `ACTIVE` o deja de ser `owner` → ese
  usuario (un owner ve toda la organización; un member, sólo sus unidades).
- Una concesión de `user_units` se borra o cambia de dueño → ese usuario.
- Un dispositivo sale de una unidad (`unit_devices.unassigned_at` pasa a tener
  valor, o la fila se borra o cambia de unidad) → quien veía esa unidad.
- Una unidad se borra (lógicamente) o cambia de organización → quien la veía.

- Un share de Teams pasa de `active` a `paused` o `revoked`, o su `expires_at`
  se acorta o pasa de NULL a una fecha → los demás miembros del team (se
  anota en `before_flush`, `_anotar_shares`, que además inserta en
  `revocation_outbox` una fila por viewer dentro de la misma transacción; el
  `after_commit` reclama esas filas con `vaciar_pendientes` y, si Valkey no
  responde, quedan para el siguiente vaciado — NEXUS-S3-05f). Alargarlo o
  quitarle la fecha reescribe la ventana en sitio sin revocar.
- El reloj de un team se acorta (`team.teams.expires_at` pasa de NULL a una
  fecha, o a una anterior — NEXUS-S3-05b2) → los viewers de cada share
  `active` del team, por el mismo camino que un share que se acorta, con
  `reason='team_shortened'`. Alargarlo o quitarle la fecha reescribe las
  ventanas de esos shares sin revocar.
- Una membresía de Teams termina (`team.members.ended_at` pasa de NULL a una
  fecha — NEXUS-S3-05b1) → ese usuario (se anota en `before_flush` en
  `usuarios` y además se inserta en `revocation_outbox` con `scope_ref` NULL
  y `reason='membership_ended'` dentro de la misma transacción; el
  `after_commit` reclama esa fila con `vaciar_pendientes`).
- Quien comparte un vehículo en Teams pierde el derecho sobre la unidad (la
  unidad se borra —`deleted_at`— o cambia de organización, o su membresía en
  `organization_users` deja de ser owner `ACTIVE` o se borra — NEXUS-S3-05b3)
  → los demás miembros del team. En `before_flush` (`_anotar_shares`, después
  de su bucle) el share pasa a `status='revoked'` por el ORM, nunca con un
  DELETE (inv-aa3bb2c7), y se inserta en `revocation_outbox` una fila por
  viewer (`viewers_del_share`, filtrado por `team_id`) con `scope_ref` NULL y
  `reason='unit_right_lost'`. Los ids y el `(team_id, member_id, reason)`
  quedan en `session.info` y el `after_commit` los reclama igual que los demás
  shares. Ahí no se escribe en Valkey (inv-3f617d0b).
- Una unidad compartida en Teams pierde un GPS (su `UnitDevice` abierto se
  cierra, cambia de `unit_id` o se borra — NEXUS-S3-BLK-02) → los demás
  miembros del team de cada share de vehículo `active` sobre esa unidad. El
  share sigue `active`: quien comparte conserva el derecho y el viewer, al
  pedir otro token, ve lo que la unidad tenga entonces. En `before_flush`
  (`_anotar_shares`) se inserta en `revocation_outbox` una fila por viewer
  (`viewers_del_share`, filtrado por `team_id`) con `scope_ref` NULL y
  `reason='unit_device_changed'`, y el `after_commit` las reclama igual que
  las de los demás shares. Es aparte de "quien veía esa unidad" (arriba), que
  solo cubre concesiones y owners, no a los viewers de un team.

"Quien veía la unidad" son sus concesiones en `user_units` más los owners
activos de su organización (la de antes, si se movió).

Y lo que apaga una organización entera (`app/services/suspension.py`):

- `organizations.status` pasa a `SUSPENDED` o `DELETED` → todos sus miembros
  activos, y los enlaces compartidos de todas sus unidades.
- `accounts.status` pasa a `SUSPENDED` o `DELETED` → lo mismo para cada
  organización de la cuenta. No baja a las subcuentas: suspenderlas es otra
  escritura, y pasa por aquí por su cuenta.

Lo que **ensancha** no revoca a propósito: el token viejo no da nada de más, y
revocarlo sólo obligaría al cliente a pedir otro.

Lo único que se salta esto es escribir sin el ORM; el mismo límite que el plano
de control, que `tests/test_control_plane_sin_escrituras_masivas.py` vigila.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid4

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session, attributes

from app.utils.datetime import as_naive_utc

logger = logging.getLogger(__name__)

_USUARIOS = "revocacion_usuarios"
_UNIDADES = "revocacion_unidades"
_ORGANIZACIONES = "revocacion_organizaciones"
_ORGS_APAGADAS = "revocacion_organizaciones_apagadas"
_CUENTAS_APAGADAS = "revocacion_cuentas_apagadas"
# Shares de Teams que el flush estrechó: tuplas `(team_id, member_id, reason)`.
_SHARES_REVOCAR = "revocacion_shares_revocar"
# Shares de Teams cuya vigencia se alargó o se quitó: `(team_id, member_id)`;
# su ventana se reescribe en sitio sin revocar.
_SHARES_REESCRIBIR = "revocacion_shares_reescribir"
# Ids de las filas de `revocation_outbox` que `before_flush` insertó en esta
# transacción (NEXUS-S3-05f): el `after_commit` vacía solo esas.
_OUTBOX_IDS = "revocacion_outbox_ids"
# Los mismos ids repartidos por el share que los encoló:
# `(team_id, member_id, reason)` → [ids]. Una fila pertenece a un solo share
# (si dos shares del flush comparten viewer y motivo, la fila es del primero).
_OUTBOX_POR_SHARE = "revocacion_outbox_por_share"
# Ids de `revocation_outbox` encolados en `before_flush` al terminar membresías
# de Teams (`ended_at` pasa de NULL a una fecha) o al acortar una que sigue
# abierta: lista de `(id, user_id, reason)`.
_OUTBOX_MEMBRESIAS = "revocacion_outbox_membresias"
_MOTIVO_MEMBRESIA_TERMINADA = "membership_ended"
# Quien comparte pierde el derecho sobre la unidad (NEXUS-S3-05b3).
_MOTIVO_DERECHO_PERDIDO = "unit_right_lost"
# La unidad compartida pierde un GPS (NEXUS-S3-BLK-02): se revoca a los viewers
# del share, que sigue `active`.
_MOTIVO_GPS_CAMBIADO = "unit_device_changed"
# `team_members.expires_at` se acorta con la membresía abierta: se revoca al
# propio miembro y a los viewers de sus shares activos (NEXUS-S3-05b2, T7).
_MOTIVO_MEMBRESIA_ACORTADA = "membership_shortened"
# `teams.expires_at` se acorta: se revocan los viewers de cada share activo.
_MOTIVO_TEAM_ACORTADO = "team_shortened"

# Reintentos del `after_commit` al vaciar sus filas del outbox (NEXUS-S3-05f):
# un intento y, si quedan pendientes, uno más tras cada espera (segundos).
# Cortas a propósito: el `after_commit` corre en el hilo del request.
REINTENTOS_ESPERAS: tuple[float, ...] = (0.05, 0.1, 0.2)
_dormir: Callable[[float], None] = time.sleep

_fabrica_de_store: Optional[Callable[[], Any]] = None


def usar_store(fabrica: Optional[Callable[[], Any]]) -> None:
    """Cambia de dónde sale el store. Los tests lo usan para no hablar con Valkey."""
    global _fabrica_de_store
    _fabrica_de_store = fabrica


def _obtener_store() -> Any:
    if _fabrica_de_store is not None:
        return _fabrica_de_store()
    # El mismo singleton que inyectan los endpoints: reutiliza el pool.
    from app.api.deps import get_scope_store

    return get_scope_store()


# ---------------------------------------------------------------------------
# 1. Qué estrechó el flush
# ---------------------------------------------------------------------------


def _valor(v: Any) -> Any:
    return getattr(v, "value", v)


# El valor anterior no se conoce cuando el atributo estaba expirado (p. ej. tras
# un commit) al asignarlo: SQLAlchemy no lo carga para compararlo. Se trata
# como si estrechara: revocar de más es inofensivo, de menos no.
_DESCONOCIDO = object()


def _anterior(obj: Any, atributo: str) -> tuple[bool, Any]:
    """`(cambió, valor anterior)` del atributo en este flush."""
    historia = inspect(obj).attrs[atributo].history
    if not historia.has_changes():
        return False, _valor(getattr(obj, atributo))
    if historia.deleted:
        return True, _valor(historia.deleted[0])
    return True, _DESCONOCIDO


def _clave_anterior(obj: Any, atributo: str) -> Any:
    """La clave de antes del flush si se conoce; si no, la actual."""
    _, previo = _anterior(obj, atributo)
    return _valor(getattr(obj, atributo)) if previo is _DESCONOCIDO else previo


def _anotar(session: Session, _flush_context: Any) -> None:
    from app.models.account import Account, AccountStatus
    from app.models.organization import Organization, OrganizationStatus
    from app.models.organization_user import (
        MembershipStatus,
        OrganizationRole,
        OrganizationUser,
    )
    from app.models.unit import Unit
    from app.models.unit_device import UnitDevice
    from app.models.user import User, UserStatus
    from app.models.user_unit import UserUnit

    usuarios: set[UUID] = session.info.setdefault(_USUARIOS, set())
    unidades: set[UUID] = session.info.setdefault(_UNIDADES, set())
    organizaciones: set[UUID] = session.info.setdefault(_ORGANIZACIONES, set())
    orgs_apagadas: set[UUID] = session.info.setdefault(_ORGS_APAGADAS, set())
    cuentas_apagadas: set[UUID] = session.info.setdefault(_CUENTAS_APAGADAS, set())
    apaga_org = (OrganizationStatus.SUSPENDED.value, OrganizationStatus.DELETED.value)
    apaga_cuenta = (AccountStatus.SUSPENDED.value, AccountStatus.DELETED.value)

    era_owner = (OrganizationRole.OWNER.value, _DESCONOCIDO)
    era_activa = (MembershipStatus.ACTIVE.value, _DESCONOCIDO)
    estaba_abierto = (None, _DESCONOCIDO)

    for obj in session.deleted:
        if isinstance(obj, (OrganizationUser, UserUnit)):
            usuarios.add(_clave_anterior(obj, "user_id"))
        elif isinstance(obj, UnitDevice):
            unidades.add(_clave_anterior(obj, "unit_id"))

    for obj in session.dirty:
        if isinstance(obj, Organization):
            if _anterior(obj, "status")[0] and _valor(obj.status) in apaga_org:
                orgs_apagadas.add(obj.id)
        elif isinstance(obj, Account):
            if _anterior(obj, "status")[0] and _valor(obj.status) in apaga_cuenta:
                cuentas_apagadas.add(obj.id)
        elif isinstance(obj, User):
            cambio, _ = _anterior(obj, "status")
            if cambio and _valor(obj.status) != UserStatus.ACTIVE.value:
                usuarios.add(obj.id)
        elif isinstance(obj, OrganizationUser):
            cambio_rol, rol = _anterior(obj, "role")
            cambio_estado, estado = _anterior(obj, "status")
            cambio_clave = (
                _anterior(obj, "user_id")[0] or _anterior(obj, "organization_id")[0]
            )
            if (
                (cambio_rol and rol in era_owner)
                or (cambio_estado and estado in era_activa)
                or cambio_clave
            ):
                usuarios.add(_clave_anterior(obj, "user_id"))
        elif isinstance(obj, UserUnit):
            # Quitarle a una concesión el histórico también estrecha.
            cambio_hist, hist = _anterior(obj, "include_history")
            pierde_historia = cambio_hist and hist in (True, _DESCONOCIDO)
            if (
                _anterior(obj, "user_id")[0]
                or _anterior(obj, "unit_id")[0]
                or pierde_historia
            ):
                usuarios.add(_clave_anterior(obj, "user_id"))
        elif isinstance(obj, UnitDevice):
            cambio_fin, fin = _anterior(obj, "unassigned_at")
            cierra = (
                cambio_fin and fin in estaba_abierto and obj.unassigned_at is not None
            )
            if cierra or _anterior(obj, "unit_id")[0]:
                unidades.add(_clave_anterior(obj, "unit_id"))
        elif isinstance(obj, Unit):
            cambio_borrado, borrado = _anterior(obj, "deleted_at")
            borra = (
                cambio_borrado
                and borrado in estaba_abierto
                and obj.deleted_at is not None
            )
            cambio_org, org = _anterior(obj, "organization_id")
            if borra or cambio_org:
                unidades.add(obj.id)
                if cambio_org and org not in (None, _DESCONOCIDO):
                    organizaciones.add(org)


_SHARE_ACTIVO = "active"
_SHARE_CORTA = ("paused", "revoked")


def _historia(obj: Any, atributo: str) -> tuple[bool, Any]:
    """`(cambió, valor anterior)` con `attributes.get_history`, sin cargar nada.

    Si el atributo estaba expirado al asignarlo, el anterior es `_DESCONOCIDO`.
    """
    historia = attributes.get_history(obj, atributo, attributes.PASSIVE_NO_FETCH)
    if not historia.added and not historia.deleted:
        return False, _valor(getattr(obj, atributo))
    if historia.deleted:
        return True, _valor(historia.deleted[0])
    return True, _DESCONOCIDO


def _clasificar_share(obj: Any) -> Optional[str]:
    """Qué hacer con un `TeamShare` modificado: el motivo de revocar
    (`"paused"`, `"revoked"`, `"shortened"`), `"rewrite"` o None.

    - `status` pasa de `active` a `paused`/`revoked` → revocar con ese motivo.
    - `expires_at` pasa de NULL a una fecha, o se acorta → `"shortened"`.
    - `expires_at` se alarga, o pasa a NULL, con el share `active` → reescribir.
    - Reactivar (`paused`→`active`) y tocar un share ya `paused`/`revoked` no
      hacen nada.

    Si el valor anterior no se conoce se trata como si estrechara: revocar de
    más es inofensivo, de menos no.
    """
    cambio_estado, estado_antes = _historia(obj, "status")
    estado = _valor(obj.status)
    if cambio_estado and estado in _SHARE_CORTA:
        if estado_antes in (_SHARE_ACTIVO, _DESCONOCIDO):
            return estado

    if estado != _SHARE_ACTIVO:
        return None

    return _clasificar_vencimiento(obj)


def _clasificar_vencimiento(obj: Any) -> Optional[str]:
    """Cómo cambió `obj.expires_at` en este flush: `"shortened"` si pasa de
    NULL a una fecha o se acorta, `"rewrite"` si se alarga o pasa a NULL, None
    si no cambió. Un anterior desconocido con fecha nueva cuenta como acortar.
    """
    cambio_vence, vence_antes = _historia(obj, "expires_at")
    if not cambio_vence:
        return None
    # Normalizar a UTC naive: comparar aware contra naive lanza TypeError
    # dentro del flush y rompería el PATCH.
    vence = as_naive_utc(obj.expires_at)
    if vence_antes is _DESCONOCIDO:
        return "shortened" if vence is not None else "rewrite"
    vence_antes = as_naive_utc(vence_antes)
    if vence == vence_antes:
        return None
    if vence is None:
        return "rewrite"
    if vence_antes is None or vence < vence_antes:
        return "shortened"
    return "rewrite"


# Campos cuyo cambio puede quitarle a un sharer el derecho sobre un vehículo.
_CAMPOS_UNIDAD = ("deleted_at", "organization_id")
_CAMPOS_MEMBRESIA = ("role", "status", "organization_id", "user_id")


def _cambio_relevante(obj: Any, campos: tuple[str, ...]) -> bool:
    return any(_historia(obj, campo)[0] for campo in campos)


def _derecho(
    defecto: bool,
    unit_deleted_at: Any,
    unit_org_id: Any,
    team_account_id: Optional[UUID],
    membresia: Any,
    cuenta_de: Callable[[UUID], Optional[UUID]],
) -> bool:
    """`_derecho_a_compartir` con valores que pueden ser `_DESCONOCIDO`.

    `membresia` es `(role, status)`, `None` (sin membresía) o `_DESCONOCIDO`.
    Si algo no se conoce devuelve `defecto`: True para el estado de antes
    (tenía derecho) y False para el de después (lo perdió). Así, ante la duda,
    se revoca: revocar de más es inofensivo, de menos no.
    """
    from app.services.team_share_service import _derecho_a_compartir

    rol, estado = membresia if isinstance(membresia, tuple) else (None, None)
    if _DESCONOCIDO in (unit_deleted_at, unit_org_id, membresia, rol, estado):
        return defecto
    return _derecho_a_compartir(
        unit_deleted_at=unit_deleted_at,
        unit_account_id=cuenta_de(unit_org_id) if unit_org_id is not None else None,
        team_account_id=team_account_id,
        sharer_role=rol,
        sharer_status=estado,
    )


def _revocar_shares_sin_derecho(session: Session) -> list[tuple[UUID, UUID]]:
    """`before_flush` (NEXUS-S3-05b3): marca `revoked` los `TeamShare` de
    vehículo que pasan de tener derecho a no tenerlo por este flush, y
    devuelve sus `(team_id, member_id)`.

    Qué quita el derecho (regla única `_derecho_a_compartir`):

    a. un `Unit` dirty cuyo `deleted_at` o `organization_id` cambia → todos los
       shares no revocados de esa unidad, cada uno con la membresía de su
       sharer en la organización de antes y en la de después;
    b. un `OrganizationUser` dirty cuyo `role`, `status`, `organization_id` o
       `user_id` cambia → los shares no revocados cuyo `member.user_id` es el
       `user_id` de antes y cuya unidad es de la `organization_id` de antes;
    c. un `OrganizationUser` en `session.deleted` → igual que (b).

    Los inserts (`session.new`) nunca quitan derecho: no se evalúan, solo se
    tienen en cuenta como estado «después». El estado de antes sale de la
    historia del objeto que cambió y, si no cambió, de la tabla (la base aún
    no tiene este flush); el de después, de los objetos de la sesión y, si no
    están, de la tabla. Un valor anterior `_DESCONOCIDO` cuenta como «tenía
    derecho»; uno nuevo, como «no lo tiene».

    Las lecturas van por `session.connection()`; el cambio de estado, por el
    ORM (`session.query(TeamShare)` + asignar `status`) para que pase por los
    listeners: nunca `DELETE`, `db.delete` (inv-aa3bb2c7) ni un UPDATE por la
    conexión. Si nada relevante cambió, no hace ninguna consulta.
    """
    from sqlalchemy import and_, or_, select

    from app.models.organization import Organization
    from app.models.organization_user import OrganizationUser
    from app.models.team import Team, TeamMember, TeamShare
    from app.models.unit import Unit

    # 1. Qué cambió (en memoria, sin consultas).
    # unit_id → (deleted_at, organization_id) antes y después.
    unidad_antes: dict[UUID, tuple[Any, Any]] = {}
    unidad_despues: dict[UUID, tuple[Any, Any]] = {}
    # (organization_id, user_id) → (role, status) | None | _DESCONOCIDO.
    memb_antes: dict[tuple[Any, Any], Any] = {}
    memb_despues: dict[tuple[Any, Any], Any] = {}
    claves_perdidas: set[tuple[Any, Any]] = set()

    for obj in session.dirty:
        if isinstance(obj, Unit) and _cambio_relevante(obj, _CAMPOS_UNIDAD):
            unidad_antes[obj.id] = (
                _historia(obj, "deleted_at")[1],
                _historia(obj, "organization_id")[1],
            )
            unidad_despues[obj.id] = (obj.deleted_at, obj.organization_id)
        elif isinstance(obj, OrganizationUser) and _cambio_relevante(
            obj, _CAMPOS_MEMBRESIA
        ):
            clave = (
                _clave_anterior(obj, "organization_id"),
                _clave_anterior(obj, "user_id"),
            )
            memb_antes[clave] = (_historia(obj, "role")[1], _historia(obj, "status")[1])
            claves_perdidas.add(clave)
    for obj in session.deleted:
        if isinstance(obj, OrganizationUser):
            clave = (
                _clave_anterior(obj, "organization_id"),
                _clave_anterior(obj, "user_id"),
            )
            memb_antes[clave] = (_historia(obj, "role")[1], _historia(obj, "status")[1])
            claves_perdidas.add(clave)
            memb_despues[clave] = None

    if not unidad_antes and not claves_perdidas:
        return []

    # Estado «después» de las membresías que siguen en la sesión. Primero se
    # vacían las claves que se dejan, luego se ponen las nuevas: si dos filas
    # se intercambian la clave, gana la que la tiene ahora.
    for clave in claves_perdidas:
        memb_despues.setdefault(clave, None)
    for obj in list(session.dirty) + list(session.new):
        if isinstance(obj, OrganizationUser) and obj not in session.deleted:
            memb_despues[(obj.organization_id, obj.user_id)] = (
                _valor(obj.role),
                _valor(obj.status),
            )

    # 2. Shares afectados, leídos en la transacción (estado antes del flush).
    conn = session.connection()
    shares = TeamShare.__table__
    teams = Team.__table__
    miembros = TeamMember.__table__
    unidades = Unit.__table__
    afectan = []
    if unidad_antes:
        afectan.append(shares.c.unit_id.in_(list(unidad_antes)))
    for org_id, user_id in claves_perdidas:
        afectan.append(
            and_(miembros.c.user_id == user_id, unidades.c.organization_id == org_id)
        )
    filas = conn.execute(
        select(
            shares.c.id,
            shares.c.team_id,
            shares.c.member_id,
            shares.c.unit_id,
            teams.c.account_id,
            miembros.c.user_id,
            unidades.c.organization_id,
            unidades.c.deleted_at,
        )
        .select_from(
            shares.join(teams, teams.c.id == shares.c.team_id)
            .join(miembros, miembros.c.id == shares.c.member_id)
            .join(unidades, unidades.c.id == shares.c.unit_id)
        )
        .where(
            shares.c.source_type == "vehicle",
            shares.c.status != "revoked",
            or_(*afectan),
        )
    ).all()
    if not filas:
        return []

    cuentas: dict[UUID, Optional[UUID]] = {}
    nuevas_orgs = {o.id: o for o in session.new if isinstance(o, Organization)}

    def cuenta_de(org_id: UUID) -> Optional[UUID]:
        # Mismo fallback que `TeamService.resolve_account_id`: si la
        # organización no existe, su id hace de cuenta (y no casará con
        # ningún team).
        if org_id not in cuentas:
            if org_id in nuevas_orgs:
                cuentas[org_id] = nuevas_orgs[org_id].account_id
            else:
                cuenta = conn.execute(
                    select(Organization.__table__.c.account_id).where(
                        Organization.__table__.c.id == org_id
                    )
                ).scalar()
                cuentas[org_id] = cuenta if cuenta is not None else org_id
        return cuentas[org_id]

    en_tabla: dict[tuple[Any, Any], Any] = {}

    def membresia_en_tabla(org_id: Any, user_id: Any) -> Any:
        clave = (org_id, user_id)
        if clave not in en_tabla:
            tabla = OrganizationUser.__table__
            fila = conn.execute(
                select(tabla.c.role, tabla.c.status).where(
                    tabla.c.organization_id == org_id, tabla.c.user_id == user_id
                )
            ).first()
            en_tabla[clave] = (fila.role, fila.status) if fila is not None else None
        return en_tabla[clave]

    def membresia(memb: dict[tuple[Any, Any], Any], org_id: Any, user_id: Any) -> Any:
        if org_id is _DESCONOCIDO:
            return _DESCONOCIDO
        if (org_id, user_id) in memb:
            return memb[(org_id, user_id)]
        return membresia_en_tabla(org_id, user_id)

    # 3. Los que pasan de True a False.
    perdidos: dict[UUID, tuple[UUID, UUID]] = {}
    for fila in filas:
        borrada_antes, org_antes = unidad_antes.get(
            fila.unit_id, (fila.deleted_at, fila.organization_id)
        )
        borrada_despues, org_despues = unidad_despues.get(
            fila.unit_id, (fila.deleted_at, fila.organization_id)
        )
        antes = _derecho(
            True,
            borrada_antes,
            org_antes,
            fila.account_id,
            membresia(memb_antes, org_antes, fila.user_id),
            cuenta_de,
        )
        if not antes:
            continue
        despues = _derecho(
            False,
            borrada_despues,
            org_despues,
            fila.account_id,
            membresia(memb_despues, org_despues, fila.user_id),
            cuenta_de,
        )
        if not despues:
            perdidos[fila.id] = (fila.team_id, fila.member_id)

    if not perdidos:
        return []
    # Marcar `revoked` por el ORM: entra en este mismo flush. Así el share no
    # revive si el sharer recupera el derecho y libera `uq_team_shares_live_unit`.
    for share in session.query(TeamShare).filter(TeamShare.id.in_(list(perdidos))):
        share.status = "revoked"
    return [perdidos[i] for i in sorted(perdidos, key=str)]


def _previo_sin_cargar(obj: Any, atributo: str) -> tuple[bool, Any]:
    """`_historia` sin disparar un SELECT: si el atributo no está cargado (y,
    por tanto, no se asignó en este flush) devuelve `(False, _DESCONOCIDO)`."""
    if atributo in inspect(obj).unloaded:
        return False, _DESCONOCIDO
    return _historia(obj, atributo)


def _unidades_que_pierden_gps(session: Session) -> set[UUID]:
    """Unidades que se quedan sin un GPS por este flush (NEXUS-S3-BLK-02), en
    memoria y sin consultas:

    - un `UnitDevice` dirty cuyo `unassigned_at` pasa de NULL (o desconocido)
      a una fecha, o cuyo `unit_id` cambia → la unidad de antes
      (`_clave_anterior`);
    - un `UnitDevice` en `session.deleted` que estaba abierto (o no se sabe)
      → su unidad. Borrar una asignación ya cerrada no quita nada.

    Asignar un GPS (`session.new`) ensancha y no cuenta.
    """
    from app.models.unit_device import UnitDevice

    estaba_abierto = (None, _DESCONOCIDO)
    unidades: set[UUID] = set()
    for obj in session.dirty:
        if not isinstance(obj, UnitDevice):
            continue
        if not session.is_modified(obj, include_collections=False):
            continue
        cambio_fin, fin_antes = _previo_sin_cargar(obj, "unassigned_at")
        cierra = (
            cambio_fin and fin_antes in estaba_abierto and obj.unassigned_at is not None
        )
        if cierra or _previo_sin_cargar(obj, "unit_id")[0]:
            unidades.add(_clave_anterior(obj, "unit_id"))
    for obj in session.deleted:
        if isinstance(obj, UnitDevice):
            if _previo_sin_cargar(obj, "unassigned_at")[1] in estaba_abierto:
                unidades.add(_clave_anterior(obj, "unit_id"))
    unidades.discard(None)
    return unidades


def _shares_con_gps_cambiado(session: Session) -> list[tuple[UUID, UUID]]:
    """`before_flush` (NEXUS-S3-BLK-02): `(team_id, member_id)` de los
    `TeamShare` de vehículo `active` sobre las unidades que pierden un GPS en
    este flush (`_unidades_que_pierden_gps`), ordenados.

    Una sola lectura por `session.connection()` (estado de antes del flush) y
    ninguna si no cambió ningún `UnitDevice`. No toca el `status` del share:
    el sharer conserva el derecho sobre la unidad; solo cambia qué GPS se ve
    a través de ella, así que basta con cortar los tokens de los viewers.
    """
    from sqlalchemy import select

    from app.models.team import TeamShare

    unidades = _unidades_que_pierden_gps(session)
    if not unidades:
        return []
    shares = TeamShare.__table__
    filas = session.connection().execute(
        select(shares.c.team_id, shares.c.member_id)
        .where(
            shares.c.source_type == "vehicle",
            shares.c.status == _SHARE_ACTIVO,
            shares.c.unit_id.in_(sorted(unidades, key=str)),
        )
        .distinct()
    )
    return sorted(
        {
            (fila.team_id, fila.member_id)
            for fila in filas
            if fila.team_id is not None and fila.member_id is not None
        },
        key=lambda par: (str(par[0]), str(par[1])),
    )


def _shares_activos_del_team(conn: Any, team_id: UUID) -> list[UUID]:
    """`member_id` de los `TeamShare` con `status='active'` del team, leídos
    con la conexión de la propia transacción. Solo ese `team_id`: nunca otro
    team ni otra marca (inv-92f86dc3)."""
    from sqlalchemy import select

    from app.models.team import TeamShare

    shares = TeamShare.__table__
    return sorted(
        {
            member_id
            for (member_id,) in conn.execute(
                select(shares.c.member_id).where(
                    shares.c.team_id == team_id,
                    shares.c.status == _SHARE_ACTIVO,
                )
            )
            if member_id is not None
        },
        key=str,
    )


def _shares_activos_del_miembro(conn: Any, team_id: UUID, member_id: UUID) -> bool:
    """¿Tiene `member_id` algún `TeamShare` `active` en `team_id`? Se lee con
    la conexión de la propia transacción y siempre por `team_id`
    (inv-92f86dc3)."""
    from sqlalchemy import select

    from app.models.team import TeamShare

    shares = TeamShare.__table__
    return (
        conn.execute(
            select(shares.c.id)
            .where(
                shares.c.team_id == team_id,
                shares.c.member_id == member_id,
                shares.c.status == _SHARE_ACTIVO,
            )
            .limit(1)
        ).first()
        is not None
    )


def _anotar_shares(session: Session, _flush_context: Any, _instances: Any) -> None:
    """`before_flush`: anota los `TeamShare` que estrechan o alargan y las
    membresías de Teams (`TeamMember`) que se terminan (`ended_at`: NULL → fecha).

    Se lee la historia antes de que el flush la consuma, y dentro de
    `no_autoflush` para no disparar otro flush.

    - Por cada share que **estrecha** en este flush se inserta, en la misma
      sesión y por tanto en la misma transacción, una fila de
      `revocation_outbox` por viewer (`_encolar_en_outbox`).
    - Por cada `Team` cuyo `expires_at` se acorta (NULL → fecha, fecha →
      otra anterior, o anterior desconocido con fecha nueva) se lee con
      `session.connection()` cada `TeamShare` `active` del team y se trata
      como un share que estrecha con `reason='team_shortened'`. Alargarlo o
      ponerlo a NULL solo anota la reescritura de esas ventanas.
    - Por cada `TeamMember` cuyo `ended_at` pasa de NULL (o desconocido) a un
      valor se añade `_clave_anterior(obj, "user_id")` a `usuarios` y se
      inserta en `revocation_outbox` una fila con `viewer_user_id = ese
      usuario`, `scope_ref = NULL` y `reason = 'membership_ended'`
      (`_encolar_membresias_en_outbox`).
    - Por cada `TeamMember` que sigue abierto (`ended_at` NULL antes y después)
      cuyo `expires_at` se acorta (NEXUS-S3-05b2, T7) se encola su fila de
      miembro como viewer con `reason = 'membership_shortened'` y, si tiene
      shares `active`, `(team_id, member_id, 'membership_shortened')` por la
      vía de shares para sus viewers. Alargarlo o quitarle la fecha no encola
      nada. Si el mismo flush termina la membresía, gana el fin: el cambio de
      `expires_at` se ignora y no hay filas duplicadas.
    - Después de lo anterior, los shares de vehículo cuyo sharer pierde el
      derecho sobre la unidad en este flush (unidad borrada o reasignada,
      membresía que deja de ser owner ACTIVE o se borra —NEXUS-S3-05b3) se
      marcan `revoked` por el ORM y se encolan con `reason='unit_right_lost'`
      (`_revocar_shares_sin_derecho`), salvo los que ya estrechan por su
      propio cambio en este flush.
    - Por último, los shares de vehículo `active` cuya unidad pierde un GPS en
      este flush (`UnitDevice` que se cierra, cambia de unidad o se borra
      abierto —NEXUS-S3-BLK-02) se encolan con
      `reason='unit_device_changed'` (`_shares_con_gps_cambiado`), sin cambiar
      su `status` y salvo los que ya se revocan en este flush. Sin cambios en
      `UnitDevice`, ninguna consulta.

    Si la transacción se confirma, las revocaciones quedan pendientes aunque
    Valkey falle justo después; si se revierte, el rollback se lleva las filas.
    Los ids quedan en `session.info[_OUTBOX_IDS]`.

    Dentro de la transacción **nunca** se escribe en Valkey (inv-3f617d0b): la
    escritura la hace el `after_commit` o el vaciado del outbox.
    """
    from app.models.team import Team, TeamMember, TeamShare

    usuarios: set[UUID] = session.info.setdefault(_USUARIOS, set())
    revocar: set[tuple[UUID, UUID, str]] = session.info.setdefault(
        _SHARES_REVOCAR, set()
    )
    reescribir: set[tuple[UUID, UUID]] = session.info.setdefault(
        _SHARES_REESCRIBIR, set()
    )
    estaba_abierto = (None, _DESCONOCIDO)
    # Los que estrechan en ESTE flush (no los anotados en flushes anteriores,
    # que ya encolaron su fila). Se recogen primero: no se añade nada a la
    # sesión mientras se itera `session.dirty`.
    nuevos: list[tuple[UUID, UUID, str]] = []
    miembros_terminados: list[UUID] = []
    miembros_acortados: list[UUID] = []
    with session.no_autoflush:
        for obj in list(session.dirty):
            if isinstance(obj, TeamShare):
                if not session.is_modified(obj, include_collections=False):
                    continue
                accion = _clasificar_share(obj)
                if accion is None:
                    continue
                par = (
                    _clave_anterior(obj, "team_id"),
                    _clave_anterior(obj, "member_id"),
                )
                if accion == "rewrite":
                    reescribir.add(par)
                else:
                    revocar.add((*par, accion))
                    nuevos.append((*par, accion))
            elif isinstance(obj, Team):
                if not session.is_modified(obj, include_collections=False):
                    continue
                # El reloj del team se acorta (NEXUS-S3-05b2, T6): cada share
                # activo del team se revoca como si se acortara el suyo.
                accion = _clasificar_vencimiento(obj)
                if accion is None:
                    continue
                team_id = _clave_anterior(obj, "id")
                for member_id in _shares_activos_del_team(
                    session.connection(), team_id
                ):
                    par = (team_id, member_id)
                    if accion == "rewrite":
                        reescribir.add(par)
                    else:
                        revocar.add((*par, _MOTIVO_TEAM_ACORTADO))
                        nuevos.append((*par, _MOTIVO_TEAM_ACORTADO))
            elif isinstance(obj, TeamMember):
                if not session.is_modified(obj, include_collections=False):
                    continue
                cambio_fin, fin_antes = _historia(obj, "ended_at")
                if (
                    cambio_fin
                    and fin_antes in estaba_abierto
                    and obj.ended_at is not None
                ):
                    user_id = _clave_anterior(obj, "user_id")
                    if user_id is not None:
                        usuarios.add(user_id)
                        miembros_terminados.append(user_id)
                    # Gana el fin de membresía: su `expires_at` no se mira.
                    continue
                if obj.ended_at is not None or (cambio_fin and fin_antes is not None):
                    # Ya terminada (o reabierta, que no estrecha): nada.
                    continue
                # Membresía abierta: ¿se acorta su reloj? (NEXUS-S3-05b2, T7)
                if _clasificar_vencimiento(obj) != "shortened":
                    continue
                team_id = _clave_anterior(obj, "team_id")
                member_id = _clave_anterior(obj, "id")
                user_id = _clave_anterior(obj, "user_id")
                if user_id is not None:
                    miembros_acortados.append(user_id)
                if team_id is not None and _shares_activos_del_miembro(
                    session.connection(), team_id, member_id
                ):
                    clave = (team_id, member_id, _MOTIVO_MEMBRESIA_ACORTADA)
                    revocar.add(clave)
                    nuevos.append(clave)
        # Después del bucle (NEXUS-S3-05b3): los shares cuyo sharer pierde el
        # derecho sobre la unidad. Los que ya estrechan en este flush por su
        # propio cambio no se reclasifican ni se encolan dos veces.
        ya_en_revocar = {(t, m) for t, m, _ in nuevos}
        for par in _revocar_shares_sin_derecho(session):
            if par in ya_en_revocar:
                continue
            ya_en_revocar.add(par)
            revocar.add((*par, _MOTIVO_DERECHO_PERDIDO))
            nuevos.append((*par, _MOTIVO_DERECHO_PERDIDO))
        # Después (NEXUS-S3-BLK-02): los shares `active` cuya unidad pierde un
        # GPS. El share sigue `active`; los que ya se revocan en este flush no
        # se encolan otra vez.
        for par in _shares_con_gps_cambiado(session):
            if par in ya_en_revocar:
                continue
            ya_en_revocar.add(par)
            revocar.add((*par, _MOTIVO_GPS_CAMBIADO))
            nuevos.append((*par, _MOTIVO_GPS_CAMBIADO))
        # Si el mismo share se revoca y se reescribe, gana revocar.
        revocados = {(team_id, member_id) for team_id, member_id, _ in revocar}
        reescribir -= revocados

        if nuevos:
            _encolar_en_outbox(session, nuevos)
        if miembros_terminados:
            _encolar_membresias_en_outbox(session, miembros_terminados)
        if miembros_acortados:
            _encolar_membresias_en_outbox(
                session, miembros_acortados, reason=_MOTIVO_MEMBRESIA_ACORTADA
            )


def _encolar_membresias_en_outbox(
    session: Session,
    user_ids: list[UUID],
    reason: str = _MOTIVO_MEMBRESIA_TERMINADA,
) -> None:
    """Inserta en la sesión una fila de `revocation_outbox` por usuario cuya
    membresía de team terminó (`reason='membership_ended'`, por defecto) o se
    acortó (`'membership_shortened'`) en este flush, con `scope_ref=None`.

    Una sola fila por usuario en toda la transacción, sea cual sea el motivo:
    la fila revoca todas sus sesiones.

    Corre desde `before_flush`, dentro de `no_autoflush`: los objetos añadidos
    entran en este mismo flush y transacción. Aquí no se lee ni se escribe
    Valkey (inv-3f617d0b).
    """
    from app.models.revocation_outbox import RevocationOutbox

    ids: list[UUID] = session.info.setdefault(_OUTBOX_IDS, [])
    outbox_membresias: list[tuple[UUID, UUID, str]] = session.info.setdefault(
        _OUTBOX_MEMBRESIAS, []
    )
    ya_encolados = {uid for _, uid, _ in outbox_membresias}
    for user_id in sorted(set(user_ids), key=str):
        if user_id in ya_encolados:
            continue
        ya_encolados.add(user_id)
        fila = RevocationOutbox(
            id=uuid4(),
            scope_ref=None,
            viewer_user_id=user_id,
            reason=reason,
        )
        session.add(fila)
        ids.append(fila.id)
        outbox_membresias.append((fila.id, user_id, reason))


def _encolar_en_outbox(session: Session, shares: list[tuple[UUID, UUID, str]]) -> None:
    """Inserta en la sesión una fila de `revocation_outbox` por viewer de cada
    `(team_id, member_id, reason)`. Se llama desde `before_flush`, dentro de
    `no_autoflush`: los objetos añadidos aquí entran en este mismo flush.

    Los viewers salen de `viewers_del_share` con la conexión de la propia
    transacción, siempre filtrados por `team_id` y sin filtrar por vigencia
    (revocar de más es inofensivo): nunca nadie de otra marca (inv-92f86dc3).
    `scope_ref` va NULL: revocar todos los alcances SESSION del viewer. Aquí
    no se lee ni se escribe Valkey. Sin viewers no se inserta nada.

    Si un error sale de aquí, el flush falla y la transacción no se confirma:
    no hay cambio que estreche sin su fila en el outbox.
    """
    from app.models.revocation_outbox import RevocationOutbox

    ids: list[UUID] = session.info.setdefault(_OUTBOX_IDS, [])
    por_share: dict[tuple[UUID, UUID, str], list[UUID]] = session.info.setdefault(
        _OUTBOX_POR_SHARE, {}
    )
    conn = session.connection()
    vistos: set[tuple[UUID, str]] = set()
    for team_id, member_id, reason in shares:
        for viewer in sorted(viewers_del_share(conn, team_id, member_id), key=str):
            # Un viewer con dos shares del mismo motivo en el mismo flush:
            # una fila basta, revoca todos sus alcances SESSION.
            if (viewer, reason) in vistos:
                continue
            vistos.add((viewer, reason))
            fila = RevocationOutbox(
                id=uuid4(), scope_ref=None, viewer_user_id=viewer, reason=reason
            )
            session.add(fila)
            ids.append(fila.id)
            por_share.setdefault((team_id, member_id, reason), []).append(fila.id)


def _descartar(session: Session, *_args: Any) -> None:
    # Mismo criterio que el plano de control: si sólo se revirtió un SAVEPOINT,
    # la transacción de fuera sigue activa y lo anotado antes puede confirmarse
    # todavía. En `after_soft_rollback`, `in_transaction()` ya es False al
    # cerrarse la transacción raíz, y `is_active` distingue un SAVEPOINT vivo
    # de una transacción raíz invalidada por un error en el flush.
    if session.in_transaction() and getattr(session, "is_active", True):
        return
    for clave in (
        _USUARIOS,
        _UNIDADES,
        _ORGANIZACIONES,
        _ORGS_APAGADAS,
        _CUENTAS_APAGADAS,
        _SHARES_REVOCAR,
        _SHARES_REESCRIBIR,
        _OUTBOX_IDS,
        _OUTBOX_POR_SHARE,
        _OUTBOX_MEMBRESIAS,
    ):
        session.info.pop(clave, None)


# ---------------------------------------------------------------------------
# 2. Quién veía las unidades afectadas
# ---------------------------------------------------------------------------


def usuarios_que_ven(
    conn: Any, unidades: set[UUID], organizaciones: set[UUID]
) -> set[UUID]:
    """Concesiones de esas unidades más los owners activos de sus organizaciones."""
    if not unidades and not organizaciones:
        return set()

    usuarios: set[UUID] = set()
    orgs = set(organizaciones)
    for unidad in unidades:
        for (user_id,) in conn.execute(
            text("SELECT user_id FROM public.user_units WHERE unit_id = :u"),
            {"u": unidad},
        ):
            usuarios.add(user_id)
        for (org_id,) in conn.execute(
            text("SELECT organization_id FROM public.units WHERE id = :u"),
            {"u": unidad},
        ):
            if org_id is not None:
                orgs.add(org_id)

    for org in orgs:
        for (user_id,) in conn.execute(
            text(
                "SELECT user_id FROM public.organization_users"
                " WHERE organization_id = :o AND role = 'owner' AND status = 'ACTIVE'"
            ),
            {"o": org},
        ):
            usuarios.add(user_id)
    return usuarios


def lo_que_apaga(
    conn: Any, orgs_apagadas: set[UUID], cuentas_apagadas: set[UUID]
) -> tuple[set[UUID], set[UUID]]:
    """`(miembros activos, unidades)` de las organizaciones que se apagaron,
    directamente o por su cuenta."""
    orgs = set(orgs_apagadas)
    for cuenta in cuentas_apagadas:
        for (org_id,) in conn.execute(
            text("SELECT id FROM public.organizations WHERE account_id = :a"),
            {"a": cuenta},
        ):
            orgs.add(org_id)

    usuarios: set[UUID] = set()
    unidades: set[UUID] = set()
    for org in orgs:
        for (user_id,) in conn.execute(
            text(
                "SELECT user_id FROM public.organization_users"
                " WHERE organization_id = :o AND status = 'ACTIVE'"
            ),
            {"o": org},
        ):
            usuarios.add(user_id)
        for (unit_id,) in conn.execute(
            text("SELECT id FROM public.units WHERE organization_id = :o"),
            {"o": org},
        ):
            unidades.add(unit_id)
    return usuarios, unidades


def viewers_del_share(
    conn: Any,
    team_id: UUID,
    member_id: Optional[UUID] = None,
    *,
    solo_vigentes: bool = False,
    now: Optional[datetime] = None,
) -> set[UUID]:
    """Los demás miembros del team: quienes recibían lo que comparte `member_id`.

    Toda consulta va por `team_id`, y un team es de una sola cuenta: nunca sale
    nadie de otra marca (inv-92f86dc3). Si `member_id` no es de ese team, no se
    excluye a nadie —revocar de más es inofensivo— y nunca se mira otro team.
    Con `member_id=None` son todos los miembros del team.

    - Para **revocar** (`solo_vigentes=False`) se filtran las membresías no
      terminadas (`not_ended_filter`): un miembro vencido puede conservar un
      token emitido antes de vencer, mientras que uno ya terminado se revocó al
      cerrar su membresía.
    - Para **reescribir** (`solo_vigentes=True`) solo cuentan las membresías
      vigentes (`active_member_filter`): a nadie más le corresponde una ventana
      nueva.
    """
    from sqlalchemy import select

    from app.models.team import TeamMember
    from app.services.team_membership_filters import (
        active_member_filter,
        not_ended_filter,
    )

    miembros = TeamMember.__table__
    sharer = None
    if member_id is not None:
        sharer = conn.execute(
            select(miembros.c.user_id).where(
                miembros.c.id == member_id, miembros.c.team_id == team_id
            )
        ).scalar()
    filtro = (
        active_member_filter(miembros, now)
        if solo_vigentes
        else not_ended_filter(miembros)
    )
    return {
        user_id
        for (user_id,) in conn.execute(
            select(miembros.c.user_id).where(miembros.c.team_id == team_id, filtro)
        )
        if user_id is not None and user_id != sharer
    }


def ventanas_compartidas_de(
    conn: Any,
    shares: set[tuple[UUID, Optional[UUID]]],
    now: Optional[datetime] = None,
) -> dict[UUID, Any]:
    """viewer → lo que hoy le comparten (`AccessibleRefs` con `access: shared`),
    para los viewers vigentes de esos `(team_id, member_id)`.

    La vigencia sale de `access_control.shared_refs` —que usa
    `team_share_service.effective_expires_at`, el mínimo de los tres relojes—
    sin repetirla aquí. Cada viewer se calcula en la marca del team que lo
    trae (`teams.account_id`): nada de otra cuenta entra en sus ventanas.
    """
    from sqlalchemy import select

    from app.models.team import Team
    from app.services.access_control import AccessibleRefs, shared_refs

    teams = Team.__table__
    # (viewer, account_id) para no mezclar marcas.
    pares: set[tuple[UUID, UUID]] = set()
    for team_id, member_id in shares:
        account_id = conn.execute(
            select(teams.c.account_id).where(teams.c.id == team_id)
        ).scalar()
        if account_id is None:
            continue
        for viewer in viewers_del_share(
            conn, team_id, member_id, solo_vigentes=True, now=now
        ):
            pares.add((viewer, account_id))
    if not pares:
        return {}

    # Sesión de solo lectura sobre la conexión aparte: no hace flush, así que
    # no vuelve a disparar estos mismos eventos.
    db = Session(bind=conn)
    try:
        resultado: dict[UUID, AccessibleRefs] = {}
        for viewer, account_id in pares:
            refs = shared_refs(db, viewer, account_id, now)
            previo = resultado.get(viewer)
            if previo is None:
                resultado[viewer] = refs
            else:
                # Mismo viewer por teams de dos marcas: las referencias son
                # opacas y únicas, así que unir no cruza nada.
                resultado[viewer] = AccessibleRefs(
                    units={**previo.units, **refs.units},
                    devices={**previo.devices, **refs.devices},
                )
        return resultado
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Revocar tras el commit
# ---------------------------------------------------------------------------


def revoke_shares_for(
    team_id: UUID,
    member_id: Optional[UUID] = None,
    *,
    reason: str,
    bind: Any = None,
    ids: Optional[Iterable[UUID]] = None,
) -> set[UUID]:
    """Revoca, tras el commit, los data tokens de sesión de quienes recibían
    lo que comparte `member_id` en `team_id` (todo el team si es None).

    Ya **no escribe en Valkey** (NEXUS-S3-05f). Hay dos caminos, y los dos
    terminan en la única escritura de revocaciones de shares,
    `revocation_outbox._aplicar_fila`, vía `vaciar_pendientes`:

    1. **after_commit** (este): `before_flush` insertó en `revocation_outbox`,
       dentro de la transacción del cambio, una fila por viewer; aquí se
       reclaman esas filas (`ids`) con `vaciar_pendientes(ids=…, bind=…)`, que
       las toma con `FOR UPDATE SKIP LOCKED` en una conexión corta propia,
       escribe `:revoked` → `reason` con `revoked_marker_ttl()` y borra la
       fila. Si quedan pendientes se reintenta tras cada espera de
       `REINTENTOS_ESPERAS` (50/100/200 ms). Si al final siguen, la fila se
       queda, se loguea `revocation_marker_failed` (viewer_user_id, reason,
       attempts) y se emite la métrica del mismo nombre.
    2. **Vaciado del outbox** al arrancar y al inicio de `POST /auth/data-token`:
       recoge lo que este camino dejó pendiente.

    **Solo se invoca desde el `after_commit`** de este módulo
    (`_revocar_shares_anotados`), nunca antes del commit (inv-3f617d0b).
    `bind` es el de la sesión (Engine, o la Connection del harness de tests);
    None usa el engine de la aplicación. Nunca se usa la sesión ORM.

    Con `ids=None` se reclaman las filas pendientes de los viewers del share
    (`viewers_del_share`, siempre por `team_id`: nunca otra marca,
    inv-92f86dc3) con ese `reason`.

    Best effort: el cambio ya está confirmado en Postgres y nunca se propaga
    una excepción. Devuelve los viewers cuya revocación llegó a Valkey.
    """
    from sqlalchemy import select

    from app.models.revocation_outbox import RevocationOutbox
    from app.services.revocation_outbox import vaciar_pendientes

    tabla = RevocationOutbox.__table__
    extra = {
        "team_id": str(team_id),
        "member_id": str(member_id) if member_id is not None else None,
        "reason": reason,
    }

    def _leer(conn: Any) -> dict[UUID, UUID]:
        consulta = select(tabla.c.id, tabla.c.viewer_user_id)
        if ids is not None:
            consulta = consulta.where(tabla.c.id.in_(list(ids)))
        else:
            viewers = viewers_del_share(conn, team_id, member_id)
            if not viewers:
                return {}
            consulta = consulta.where(
                tabla.c.viewer_user_id.in_(viewers), tabla.c.reason == reason
            )
        return {fila.id: fila.viewer_user_id for fila in conn.execute(consulta)}

    try:
        if ids is not None:
            ids = list(ids)
            if not ids:
                return set()
        if bind is None:
            from app.db.session import engine as bind
        if hasattr(bind, "connect"):
            with bind.connect() as conn:
                filas = _leer(conn)
        else:
            filas = _leer(bind)
    except Exception:
        logger.exception("share_revocation_failed", extra={"extra_data": extra})
        return set()
    if not filas:
        return set()

    restantes = list(filas)
    revocados: set[UUID] = set()
    llamadas = 0
    for espera in (None, *REINTENTOS_ESPERAS):
        if espera is not None:
            _dormir(espera)
        llamadas += 1
        try:
            # La métrica se emite abajo, una vez, si tras los reintentos
            # sigue pendiente: no en cada intento.
            resultado = vaciar_pendientes(ids=restantes, bind=bind, medir_fallos=False)
        except Exception as exc:
            # Error de la base: nada se tocó, las filas siguen. Solo el tipo.
            logger.warning(
                "share_revocation_retry",
                extra={"extra_data": {**extra, "error": type(exc).__name__}},
            )
            continue
        revocados |= {filas[i] for i in resultado.aplicadas}
        # Lo que otro worker tenía bloqueado no aparece en el resultado: ese
        # worker lo aplica, aquí no se reintenta.
        restantes = list(resultado.pendientes)
        if not restantes:
            return revocados

    from app.observability.metrics import record_revocation_marker_failed

    for fila_id in restantes:
        logger.error(
            "revocation_marker_failed",
            extra={
                "extra_data": {
                    "viewer_user_id": str(filas[fila_id]),
                    "reason": reason,
                    "attempts": llamadas,
                }
            },
        )
        record_revocation_marker_failed(reason)
    return revocados


def rewrite_shared_windows(
    shares: set[tuple[UUID, Optional[UUID]]],
    *,
    bind: Any = None,
) -> int:
    """Reescribe en sitio las ventanas de lo compartido en los alcances vivos
    de los viewers vigentes de esos `(team_id, member_id)`: alargar un share o
    quitarle la fecha ensancha, y ensanchar no revoca.

    Como `revoke_shares_for`, **solo se invoca desde el `after_commit`** con
    lo que `before_flush` anotó. Las ventanas salen de
    `ventanas_compartidas_de` (vigencia de `team_share_service`, el mínimo de
    los tres relojes), leídas con conexión aparte sobre `bind` ya confirmado.
    `ScopeStore.rewrite_shared_windows` no crea campos, no toca el TTL ni
    escribe `:revoked`. Best effort: loguea y no propaga. Devuelve cuántos
    campos se sobrescribieron.
    """
    if not shares:
        return 0
    extra = {"shares": sorted(f"{t}:{m}" for t, m in shares)}
    try:
        if bind is None:
            from app.db.session import engine as bind
        if hasattr(bind, "connect"):
            with bind.connect() as conn:
                ventanas = ventanas_compartidas_de(conn, shares)
        else:
            ventanas = ventanas_compartidas_de(bind, shares)
        store = _obtener_store() if ventanas else None
    except Exception:
        logger.exception("share_rewrite_failed", extra={"extra_data": extra})
        return 0

    total = 0
    for viewer, refs in ventanas.items():
        try:
            total += store.rewrite_shared_windows(
                viewer, devices=refs.devices, units=refs.units
            )
        except Exception:
            logger.exception("share_rewrite_failed", extra={"extra_data": extra})
    return total


def _revocar_lo_anotado(session: Session) -> None:
    usuarios = session.info.pop(_USUARIOS, None) or set()
    unidades = session.info.pop(_UNIDADES, None) or set()
    organizaciones = session.info.pop(_ORGANIZACIONES, None) or set()
    orgs_apagadas = session.info.pop(_ORGS_APAGADAS, None) or set()
    cuentas_apagadas = session.info.pop(_CUENTAS_APAGADAS, None) or set()
    shares_revocar = session.info.pop(_SHARES_REVOCAR, None) or set()
    shares_reescribir = session.info.pop(_SHARES_REESCRIBIR, None) or set()
    # Las filas ya están confirmadas: sus ids no se arrastran a la transacción
    # siguiente de esta sesión; se reclaman ahora por share y por membresía.
    session.info.pop(_OUTBOX_IDS, None)
    outbox_por_share = session.info.pop(_OUTBOX_POR_SHARE, None) or {}
    outbox_membresias = session.info.pop(_OUTBOX_MEMBRESIAS, None) or []
    if shares_revocar or shares_reescribir:
        _revocar_shares_anotados(
            session, shares_revocar, shares_reescribir, outbox_por_share
        )
    if outbox_membresias:
        _vaciar_outbox_membresias(session, outbox_membresias)
        # Esos usuarios ya van cubiertos por su fila del outbox (que revoca
        # todas sus sesiones con marca `:revoked = 'membership_ended'`, o queda
        # pendiente para el siguiente vaciado si Valkey falló).
        usuarios -= {uid for _, uid, _ in outbox_membresias}
    if not (
        usuarios or unidades or organizaciones or orgs_apagadas or cuentas_apagadas
    ):
        return

    from app.services.data_token_issuance import (
        revoke_sessions_for_user,
        revoke_shares_for_unit_best_effort,
    )

    unidades_apagadas: set[UUID] = set()

    def _leer(conn: Any) -> None:
        nonlocal usuarios, unidades_apagadas
        if unidades or organizaciones:
            usuarios |= usuarios_que_ven(conn, unidades, organizaciones)
        if orgs_apagadas or cuentas_apagadas:
            miembros, unidades_apagadas = lo_que_apaga(
                conn, orgs_apagadas, cuentas_apagadas
            )
            usuarios |= miembros

    try:
        if unidades or organizaciones or orgs_apagadas or cuentas_apagadas:
            # Como en el plano de control: la sesión ya no tiene transacción, se
            # lee con una conexión aparte sobre el mismo bind.
            bind = session.get_bind()
            if hasattr(bind, "connect"):
                with bind.connect() as conn:
                    _leer(conn)
            else:
                _leer(bind)
        store = _obtener_store()
    except Exception:
        # El cambio de permisos ya está confirmado en Postgres. Si no se puede
        # revocar, el peor caso es que el token viejo viva hasta su caducidad.
        logger.exception(
            "session_revocation_failed",
            extra={"extra_data": {"units": sorted(str(u) for u in unidades)}},
        )
        return

    for user_id in usuarios:
        if user_id is not None:
            revoke_sessions_for_user(store, user_id)
    # Un enlace compartido no es de ninguna sesión: hay que apagarlo aparte, o
    # seguiría mostrando la ubicación de una organización suspendida.
    for unit_id in unidades_apagadas:
        revoke_shares_for_unit_best_effort(store, unit_id)


def _revocar_shares_anotados(
    session: Session,
    revocar: set[tuple[UUID, UUID, str]],
    reescribir: set[tuple[UUID, UUID]],
    outbox_por_share: Optional[dict[tuple[UUID, UUID, str], list[UUID]]] = None,
) -> None:
    """Shares de Teams anotados en `before_flush`: primero revocar, luego
    reescribir. Revocar gana: un share que se revoca no se reescribe.

    Revocar reclama solo las filas del outbox que ese share encoló en esta
    transacción (`outbox_por_share`); un share sin filas (sin viewers, o cuyos
    viewers ya cubría otra fila del mismo flush) no toca Valkey. Ensanchar
    (`rewrite_shared_windows`) no pasa por el outbox."""
    outbox_por_share = outbox_por_share or {}
    try:
        bind = session.get_bind()
    except Exception:
        logger.exception("share_revocation_failed")
        return
    revocados = set()
    for team_id, member_id, reason in revocar:
        revoke_shares_for(
            team_id,
            member_id,
            reason=reason,
            bind=bind,
            ids=outbox_por_share.get((team_id, member_id, reason), []),
        )
        revocados.add((team_id, member_id))
    rewrite_shared_windows(set(reescribir) - revocados, bind=bind)


def _vaciar_outbox_membresias(
    session: Session,
    filas: list[tuple[UUID, UUID, str]],
) -> set[UUID]:
    """Reclama en `after_commit` las filas de `revocation_outbox` que
    `before_flush` insertó al terminar o acortar membresías. Vacía por id y
    cada fila conserva su propio `reason` (`membership_ended` o
    `membership_shortened`).

    Mismo protocolo que `revoke_shares_for`: nunca escribe directo en Valkey,
    solo llama `vaciar_pendientes(ids=…, bind=…, medir_fallos=False)` con los
    reintentos `REINTENTOS_ESPERAS`; si alguna queda pendiente tras agotar los
    reintentos, se queda en el outbox, se loguea `revocation_marker_failed` y
    se emite la métrica. Best effort: nunca propaga.
    """
    if not filas:
        return set()

    from app.services.revocation_outbox import vaciar_pendientes

    por_id = {fila_id: user_id for fila_id, user_id, _ in filas}
    motivo = {fila_id: reason for fila_id, _, reason in filas}
    try:
        bind = session.get_bind()
    except Exception:
        logger.exception("membership_revocation_failed")
        return set()

    restantes = list(por_id)
    revocados: set[UUID] = set()
    llamadas = 0
    for espera in (None, *REINTENTOS_ESPERAS):
        if espera is not None:
            _dormir(espera)
        llamadas += 1
        try:
            resultado = vaciar_pendientes(ids=restantes, bind=bind, medir_fallos=False)
        except Exception as exc:
            logger.warning(
                "membership_revocation_retry",
                extra={"extra_data": {"error": type(exc).__name__}},
            )
            continue
        revocados |= {por_id[i] for i in resultado.aplicadas}
        restantes = list(resultado.pendientes)
        if not restantes:
            return revocados

    from app.observability.metrics import record_revocation_marker_failed

    for fila_id in restantes:
        logger.error(
            "revocation_marker_failed",
            extra={
                "extra_data": {
                    "viewer_user_id": str(por_id[fila_id]),
                    "reason": motivo[fila_id],
                    "attempts": llamadas,
                }
            },
        )
        record_revocation_marker_failed(motivo[fila_id])
    return revocados


# ---------------------------------------------------------------------------
# Registro
# ---------------------------------------------------------------------------


def registrar() -> None:
    """Engancha los momentos a toda sesión del ORM. Idempotente."""
    for nombre, funcion in (
        ("before_flush", _anotar_shares),
        ("after_flush", _anotar),
        ("after_commit", _revocar_lo_anotado),
        ("after_soft_rollback", _descartar),
    ):
        if not event.contains(Session, nombre, funcion):
            event.listen(Session, nombre, funcion)
