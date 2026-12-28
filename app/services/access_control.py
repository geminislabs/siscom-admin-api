"""
Resolución de qué unidades y dispositivos puede ver un sujeto.

SUJETO EXPLÍCITO
================
Estas funciones no deducen de quién es el alcance: se lo dicen. Un `ScopeSubject`
nombra exactamente para quién se calcula la visibilidad, y el llamante decide qué
sujeto corresponde.

Esa separación importa. El caso de una sesión de soporte —un operador de
plataforma que necesita ver los datos de un cliente concreto, con motivo y
caducidad corta— se resuelve pasando *otro sujeto*, no añadiendo una rama dentro
del resolver. Modo normal y modo soporte comparten función, no comparten
condicional: un fallo en el segundo no puede ensanchar el primero.

La traducción de "usuario autenticado" a "sujeto" vive en `subject_for_user`, que
es donde se aplica la política (hoy, el `is_master` heredado).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.device import Device
from app.models.unit import Unit
from app.models.unit_device import UnitDevice
from app.models.user import User
from app.models.user_unit import UserUnit


def es_miembro(organization_id: UUID, solo_activos: bool = True):
    """Condición SQL: `User.id` tiene membresía en `organization_id`.

    Es la única definición de «pertenecer a una organización». La autoridad es
    `organization_users`; `users.default_organization_id` es solo la
    organización con la que nació el usuario (y con la que abre sesión si no
    pide otra), y no dice a qué organizaciones pertenece. Filtrar por ella
    dejaba fuera a quien llegó desde otra organización: no aparecía en la
    lista de usuarios y no se le podían conceder unidades.

    `tests/test_pertenencia_por_membresia.py` falla si un endpoint vuelve a
    decidir pertenencia comparando `default_organization_id`.
    """
    from app.models.organization_user import MembershipStatus, OrganizationUser

    miembros = select(OrganizationUser.user_id).where(
        OrganizationUser.organization_id == organization_id
    )
    if solo_activos:
        miembros = miembros.where(
            OrganizationUser.status == MembershipStatus.ACTIVE.value
        )
    return User.id.in_(miembros)


@dataclass(frozen=True)
class ScopeSubject:
    """
    Para quién se calcula la visibilidad.

    - `user_id is None` → sujeto de organización: todas las unidades activas de
      `organization_id`.
    - `user_id` presente → sujeto de usuario: solo las unidades concedidas en
      `user_units`, siempre dentro de `organization_id`.

    Es inmutable a propósito: una vez decidido el sujeto, nada aguas abajo puede
    ensancharlo.
    """

    organization_id: UUID
    user_id: Optional[UUID] = None
    # Persona que mira, a efectos de lo que **otros** le comparten por teams
    # (NEXUS-S3-04). Es independiente de `user_id`: un owner tiene sujeto de
    # organización (sin `user_id`) y aun así recibe las unidades que le
    # comparten. Sin `viewer_id` no se añade nada compartido; así una sesión de
    # soporte, que construye el sujeto a mano, no hereda los teams de nadie.
    viewer_id: Optional[UUID] = None

    @property
    def is_organization_wide(self) -> bool:
        return self.user_id is None


def subject_for_user(user: User) -> ScopeSubject:
    """
    Traduce un usuario autenticado al sujeto cuya visibilidad le corresponde.

    Ve toda la organización en la que actúa la sesión quien es su `owner` con
    membresía activa (`User.is_owner_of`); los demás, solo sus `user_units`. Es
    la misma regla que aplica alert-distributor a push y WebSocket (ADR-008 §6).

    Antes era `users.is_master`, que es del usuario y no de la membresía: con el
    selector de cuenta, un maestro que actuaba en otra organización donde solo
    es `member` veía todas sus unidades. Para quien actúa en su organización por
    defecto no cambia nada: `owner` ≡ maestro, verificado en producción el
    19/10/2026.
    """
    if user.is_active_organization_owner:
        return ScopeSubject(organization_id=user.organization_id, viewer_id=user.id)
    return ScopeSubject(
        organization_id=user.organization_id, user_id=user.id, viewer_id=user.id
    )


def accessible_unit_ids(db: Session, subject: ScopeSubject) -> List[UUID]:
    """IDs de unidades visibles para el sujeto. Excluye unidades borradas."""
    query = db.query(Unit.id).filter(
        Unit.organization_id == subject.organization_id,
        Unit.deleted_at.is_(None),
    )

    if not subject.is_organization_wide:
        query = query.join(UserUnit, UserUnit.unit_id == Unit.id).filter(
            UserUnit.user_id == subject.user_id
        )

    return [row[0] for row in query.all()]


@dataclass(frozen=True)
class TimeWindow:
    """
    Intervalo durante el cual un sujeto pudo ver algo. `[start, end)`.

    `start = None` → sin límite inferior conocido.
    `end = None`   → **abierto**: sigue vigente ahora. Es la única forma en que se
    autorizan los datos en vivo (posición actual, WebSocket); no hay una regla
    aparte para "en vivo", es el mismo predicado evaluado en el instante actual.
    """

    start: Optional[datetime] = None
    end: Optional[datetime] = None

    @property
    def is_open(self) -> bool:
        return self.end is None

    def intersect(self, other: "TimeWindow") -> Optional["TimeWindow"]:
        """La parte común de dos ventanas, o None si no se tocan."""
        r = self.overlaps(other.start, other.end)
        return None if r is None else TimeWindow(start=r[0], end=r[1])

    def overlaps(self, frm: Optional[datetime], to: Optional[datetime]):
        """Intersección con `[frm, to)`, o None si no se solapan."""
        lo = max((x for x in (self.start, frm) if x is not None), default=None)
        hi = min((x for x in (self.end, to) if x is not None), default=None)
        if lo is not None and hi is not None and lo >= hi:
            return None
        return (lo, hi)


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    """
    Normaliza a UTC consciente de zona.

    PostgreSQL devuelve `TIMESTAMP WITH TIME ZONE`, pero cualquier fila escrita
    antes de que la columna llevara zona devuelve una fecha ingenua. Comparar
    unas con otras lanza `TypeError`, así que normalizar en la frontera evita
    que el fallo aparezca solo con datos reales.
    """
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _merge(windows: List[TimeWindow]) -> List[TimeWindow]:
    """
    Normaliza a intervalos disjuntos y ordenados.

    El esquema no impide que un dispositivo tenga asignaciones solapadas, y dos
    ventanas contiguas describen el mismo permiso que una sola. Normalizar aquí
    evita que cada consumidor tenga que hacerlo.
    """
    if not windows:
        return []

    _MIN = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(windows, key=lambda w: w.start or _MIN)

    merged = [ordered[0]]
    for w in ordered[1:]:
        last = merged[-1]
        if last.is_open:
            # Una ventana abierta absorbe todo lo posterior
            continue
        if w.start is None or w.start <= last.end:
            merged[-1] = TimeWindow(
                start=last.start,
                end=None if w.is_open else max(last.end, w.end),
            )
        else:
            merged.append(w)
    return merged


ACCESS_FULL = "full"
ACCESS_SHARED = "shared"


@dataclass(frozen=True)
class Grant:
    """
    Qué identificador interno hay detrás de una referencia opaca, y **cuándo**.

    La ventana viaja con la referencia porque el plano de datos no puede
    deducirla: hacerlo exigiría conocer el modelo de unidades y asignaciones,
    que es justo lo que no debe aprender.

    `access` (contrato v1.4, `DATA_TOKEN_SHARED_UNITS.md`): `full` para lo
    propio del sujeto; `shared` para lo que otro miembro comparte por un team,
    que el plano de datos limita a telemetría.
    """

    internal_id: str
    windows: Tuple[TimeWindow, ...] = ()
    access: str = ACCESS_FULL

    @property
    def is_live(self) -> bool:
        """Hay ventana abierta: se autorizan también los datos en vivo."""
        return any(w.is_open for w in self.windows)

    def clip(self, frm: Optional[datetime], to: Optional[datetime]) -> List[tuple]:
        """
        Recorta `[frm, to)` a lo que el sujeto pudo ver. Lista vacía = nada.

        Se recorta, no se rechaza: pedir enero–diciembre habiendo tenido el
        equipo enero–marzo devuelve enero–marzo. Aquí no hay oráculo de
        pertenencia que proteger —el sujeto ya conoce los límites de su propia
        ventana—, al contrario que con una referencia ajena, que sí se rechaza
        entera.
        """
        return [r for w in self.windows if (r := w.overlaps(frm, to)) is not None]

    def to_wire(self) -> dict:
        """
        Forma que se materializa en Valkey y que lee el plano de datos.

        `access` solo se escribe cuando es `shared`: ausente equivale a `full`
        en el contrato, y omitirlo deja byte a byte igual el valor de v1.3 para
        todo lo que no es compartido.
        """
        wire = {
            "id": self.internal_id,
            "windows": [
                {
                    "from": w.start.isoformat() if w.start else None,
                    "to": w.end.isoformat() if w.end else None,
                }
                for w in self.windows
            ],
        }
        if self.access != ACCESS_FULL:
            wire["access"] = self.access
        return wire


@dataclass(frozen=True)
class AccessibleRefs:
    """Alcance del sujeto: referencia opaca → concesión con su ventana."""

    units: Dict[UUID, Grant]
    devices: Dict[UUID, Grant]


def grant_windows(
    db: Session, subject: ScopeSubject
) -> Dict[UUID, Tuple[TimeWindow, ...]]:
    """
    Unidades visibles para el sujeto → cuándo puede ver lo ocurrido en ellas.

    Sujeto de organización: cada unidad, desde siempre. Sujeto de usuario: sólo
    las unidades con concesión **vigente**, y de cada una las ventanas de sus
    concesiones —la vigente y las retiradas de `user_unit_grants_history`—. Una
    concesión vale `[granted_at, revoked_at)`; con `include_history`, desde
    siempre hasta `revoked_at`. Sin concesión vigente no se ve la unidad, aunque
    se haya tenido antes: las ventanas pasadas sólo cuentan si hoy hay acceso.
    """
    unit_ids = accessible_unit_ids(db, subject)
    if not unit_ids:
        return {}
    if subject.is_organization_wide:
        return {u: (TimeWindow(),) for u in unit_ids}

    from app.models.user_unit import UserUnitGrantHistory

    ventanas: Dict[UUID, List[TimeWindow]] = defaultdict(list)
    vigentes = db.query(
        UserUnit.unit_id, UserUnit.granted_at, UserUnit.include_history
    ).filter(UserUnit.user_id == subject.user_id, UserUnit.unit_id.in_(unit_ids))
    for row in vigentes:
        inicio = None if row.include_history else _aware(row.granted_at)
        ventanas[row.unit_id].append(TimeWindow(start=inicio))

    retiradas = db.query(
        UserUnitGrantHistory.unit_id,
        UserUnitGrantHistory.granted_at,
        UserUnitGrantHistory.revoked_at,
        UserUnitGrantHistory.include_history,
    ).filter(
        UserUnitGrantHistory.user_id == subject.user_id,
        UserUnitGrantHistory.unit_id.in_(unit_ids),
    )
    for row in retiradas:
        inicio = None if row.include_history else _aware(row.granted_at)
        ventana = TimeWindow(start=inicio, end=_aware(row.revoked_at))
        if ventana.start is None or ventana.start < ventana.end:
            ventanas[row.unit_id].append(ventana)

    return {u: tuple(_merge(ventanas[u])) for u in unit_ids}


def shared_unit_windows(
    db: Session,
    viewer_id: UUID,
    account_id: Optional[UUID],
    now: Optional[datetime] = None,
) -> Dict[UUID, Tuple[TimeWindow, ...]]:
    """
    Unidades que **otros** miembros comparten hoy con `viewer_id` por sus teams
    (NEXUS-S3-04) → ventana del permiso.

    Un compartir cuenta si, en este instante:

    - el team es de `account_id` —la marca desde la que mira el viewer— y la
      unidad compartida es de una organización de esa misma cuenta. Nada cruza
      de marca (inv-92f86dc3): ni un miembro legado de otra marca recibe lo
      del team, ni una unidad de otra marca entra por un share. Sin
      `account_id` no entra nada;
    - el team está `ACTIVE` y no ha pasado su `expires_at`;
    - el viewer es miembro del team con membresía vigente;
    - el share es `active`, de tipo `vehicle`, y su vigencia efectiva —la
      menor entre team, membresía de quien comparte y share
      (`team_share_service.effective_expires_at`)— no ha vencido;
    - la unidad no está borrada;
    - quien comparte sigue siendo `owner` con membresía `ACTIVE` en la
      organización actual de la unidad (la regla de `User.is_owner_of`). El
      `before_flush` ya marca `revoked` el share cuando A pierde ese derecho
      (NEXUS-S3-05b3); este filtro es defensa en profundidad ante cambios
      hechos sin el ORM (un UPDATE directo a `units` u `organization_users`).

    Lo que el viewer comparte él mismo no cuenta: si es suyo, lo ve por
    derecho propio, y si perdió ese derecho, compartirlo consigo mismo no puede
    devolvérselo.

    La ventana es `[desde, vence)`: `desde` es el más tardío entre la creación
    del share y la entrada del viewer al team —quien llega después no hereda
    el histórico anterior—, y `vence` la vigencia efectiva (abierta si no la
    hay). No hay historial de pausas: un share reactivado cubre también el
    tiempo que estuvo pausado.
    """
    from sqlalchemy import exists
    from sqlalchemy.orm import aliased

    from app.models.organization import Organization
    from app.models.organization_user import (
        MembershipStatus,
        OrganizationRole,
        OrganizationUser,
    )
    from app.models.team import Team, TeamMember, TeamShare
    from app.schemas.team import ShareSourceType, ShareStatus, TeamStatus
    from app.services.team_membership_filters import active_member_filter
    from app.services.team_share_service import effective_expires_at, is_effective

    if account_id is None:
        return {}

    moment = now or datetime.now(timezone.utc)
    viewer = aliased(TeamMember)
    sharer = aliased(TeamMember)
    # EXISTS correlacionado y no JOIN: un JOIN duplicaría filas si hubiera
    # varias membresías que casan; aquí solo importa que exista una.
    sharer_es_owner = exists().where(
        OrganizationUser.organization_id == Unit.organization_id,
        OrganizationUser.user_id == sharer.user_id,
        OrganizationUser.role == OrganizationRole.OWNER.value,
        OrganizationUser.status == MembershipStatus.ACTIVE.value,
    )

    rows = (
        db.query(TeamShare, Team, sharer, viewer.joined_at, viewer.expires_at)
        .join(Team, Team.id == TeamShare.team_id)
        .join(sharer, sharer.id == TeamShare.member_id)
        .join(viewer, viewer.team_id == TeamShare.team_id)
        .join(Unit, Unit.id == TeamShare.unit_id)
        .join(Organization, Organization.id == Unit.organization_id)
        .filter(
            viewer.user_id == viewer_id,
            sharer.user_id != viewer_id,
            active_member_filter(viewer, moment),
            active_member_filter(sharer, moment),
            Team.account_id == account_id,
            Organization.account_id == Team.account_id,
            Team.status == TeamStatus.ACTIVE.value,
            TeamShare.status == ShareStatus.ACTIVE.value,
            TeamShare.source_type == ShareSourceType.VEHICLE.value,
            Unit.deleted_at.is_(None),
            sharer_es_owner,
        )
        .all()
    )

    ventanas: Dict[UUID, List[TimeWindow]] = defaultdict(list)
    for share, team, miembro, viewer_joined_at, vence_viewer in rows:
        if not is_effective(team, miembro, share, moment):
            continue
        candidatos = [
            m
            for m in (effective_expires_at(team, miembro, share), vence_viewer)
            if m is not None
        ]
        fin = min((_aware(m) for m in candidatos), default=None)
        inicios = [m for m in (_aware(share.created_at), _aware(viewer_joined_at)) if m]
        inicio = max(inicios) if inicios else None
        ventana = TimeWindow(start=inicio, end=fin)
        if ventana.start is None or ventana.end is None or ventana.start < ventana.end:
            ventanas[share.unit_id].append(ventana)

    return {u: tuple(_merge(w)) for u, w in ventanas.items()}


def _device_grants(
    db: Session,
    concesiones: Dict[UUID, Tuple[TimeWindow, ...]],
    access: str,
) -> Dict[UUID, Grant]:
    """
    Dispositivos de esas unidades, con su ventana recortada a la concesión.

    Por derecho propio entran también los que ya salieron de la unidad, con la
    ventana cerrada (el histórico). Por `shared`, solo los que están **hoy**
    (NEXUS-S3-BLK-02): se comparte la unidad, no los GPS que tuvo, y uno
    retirado puede estar ya en otra unidad, organización o marca. Dejarlo con
    la ventana cerrada seguiría entregando su referencia y su IMEI al viewer.
    """
    if not concesiones:
        return {}
    query = (
        db.query(
            Device.device_ref,
            Device.device_id,
            UnitDevice.unit_id,
            UnitDevice.assigned_at,
            UnitDevice.unassigned_at,
        )
        .join(UnitDevice, UnitDevice.device_id == Device.device_id)
        .filter(UnitDevice.unit_id.in_(list(concesiones)))
    )
    if access == ACCESS_SHARED:
        query = query.filter(UnitDevice.unassigned_at.is_(None))
    rows = query.all()

    por_ref: Dict[UUID, List[TimeWindow]] = defaultdict(list)
    id_por_ref: Dict[UUID, str] = {}
    for row in rows:
        en_la_unidad = TimeWindow(
            start=_aware(row.assigned_at), end=_aware(row.unassigned_at)
        )
        for concesion in concesiones[row.unit_id]:
            recorte = en_la_unidad.intersect(concesion)
            if recorte is not None:
                por_ref[row.device_ref].append(recorte)
        id_por_ref[row.device_ref] = row.device_id

    return {
        ref: Grant(
            internal_id=id_por_ref[ref], windows=tuple(_merge(windows)), access=access
        )
        for ref, windows in por_ref.items()
    }


def _unit_grants(
    db: Session,
    concesiones: Dict[UUID, Tuple[TimeWindow, ...]],
    access: str,
) -> Dict[UUID, Grant]:
    if not concesiones:
        return {}
    return {
        row.unit_ref: Grant(
            internal_id=str(row.id), windows=concesiones[row.id], access=access
        )
        for row in db.query(Unit.unit_ref, Unit.id)
        .filter(Unit.id.in_(list(concesiones)))
        .all()
    }


def accessible_refs(
    db: Session, subject: ScopeSubject, now: Optional[datetime] = None
) -> AccessibleRefs:
    """
    Alcance del sujeto, indexado por identificador **opaco** y con ventana.

    La pregunta que responde no es "¿puede ver el dispositivo X?" —un booleano
    derivado del estado actual, incapaz de decir nada del pasado— sino "¿puede
    ver el dispositivo X **entre t1 y t2**?". El historial de `unit_devices` ya
    contiene la respuesta; antes se descartaba filtrando por asignación activa.

    Son **varios** intervalos por dispositivo, no uno: un equipo puede estar en
    una flota, irse a otra y volver, y un modelo de intervalo único falla justo
    en ese caso.

    LÍMITE DEL ESQUEMA: `unit_devices` tiene `UNIQUE(unit_id, device_id)`, así que
    un dispositivo no puede reasignarse **a la misma unidad** dos veces. El caso
    del equipo que se va y vuelve solo produce dos ventanas si vuelve a una unidad
    distinta de la organización; volver a la misma no es representable sin
    levantar esa restricción.

    Para un sujeto de usuario la ventana del dispositivo se **recorta** además
    con la de su concesión sobre la unidad (`grant_windows`): una concesión da
    lo ocurrido mientras estuvo vigente, salvo `include_history` (migración
    046). Un sujeto de organización ve la unidad desde siempre.

    COMPARTIDO (NEXUS-S3-04): con `subject.viewer_id`, se añaden las unidades
    que otros miembros le comparten hoy por sus teams (`shared_unit_windows`),
    con `access: shared` y la vigencia del permiso como ventana, y de sus
    dispositivos solo los asignados hoy (`_device_grants`). Lo propio
    **gana siempre**: una unidad o un dispositivo que el sujeto ya ve por
    derecho propio conserva `access: full` y su ventana, y lo compartido no se
    le suma — ni lo degrada a `shared` ni le ensancha la ventana.

    Que el `device_id` (el IMEI) figure como valor no contradice la migración de
    referencias: siscom-api ya tiene todos los IMEIs, sus tablas están indexadas
    por ellos. La referencia existe para que el IMEI no llegue al navegador ni a
    las URLs.
    """
    concesiones = grant_windows(db, subject)
    units = _unit_grants(db, concesiones, ACCESS_FULL)
    devices = _device_grants(db, concesiones, ACCESS_FULL)

    if subject.viewer_id is not None:
        from app.models.organization import Organization

        # La marca la fija la organización en la que actúa la sesión, igual
        # que `TeamService.require_same_account`. Si no existe, no hay marca y
        # no entra nada compartido.
        account_id = (
            db.query(Organization.account_id)
            .filter(Organization.id == subject.organization_id)
            .scalar()
        )
        compartidas = {
            unit_id: ventanas
            for unit_id, ventanas in shared_unit_windows(
                db, subject.viewer_id, account_id, now
            ).items()
            if unit_id not in concesiones
        }
        for ref, grant in _unit_grants(db, compartidas, ACCESS_SHARED).items():
            units.setdefault(ref, grant)
        for ref, grant in _device_grants(db, compartidas, ACCESS_SHARED).items():
            devices.setdefault(ref, grant)

    return AccessibleRefs(units=units, devices=devices)


def shared_refs(
    db: Session,
    viewer_id: UUID,
    account_id: Optional[UUID],
    now: Optional[datetime] = None,
) -> AccessibleRefs:
    """
    Solo lo que otros comparten hoy con `viewer_id` dentro de la marca
    `account_id`, como concesiones `access: shared` por referencia opaca.

    Es lo que `ScopeStore.rewrite_shared_windows` reescribe al alargar un share
    (NEXUS-S3-05a). El script solo toca campos que ya son `shared` en el
    alcance vivo, así que no hace falta excluir lo que el viewer ve por derecho
    propio: esos campos son `full` y no se sobrescriben.
    """
    compartidas = shared_unit_windows(db, viewer_id, account_id, now)
    return AccessibleRefs(
        units=_unit_grants(db, compartidas, ACCESS_SHARED),
        devices=_device_grants(db, compartidas, ACCESS_SHARED),
    )


def get_accessible_unit_ids(db: Session, user: User) -> List[UUID]:
    """
    Atajo para el caso habitual: la visibilidad del propio usuario autenticado.

    Equivale a `accessible_unit_ids(db, subject_for_user(user))`.
    """
    return accessible_unit_ids(db, subject_for_user(user))
