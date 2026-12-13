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
  anota en `before_flush`, `_anotar_shares`). Alargarlo o quitarle la fecha
  reescribe la ventana en sitio sin revocar.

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
from datetime import datetime
from typing import Any, Callable, Optional
from uuid import UUID

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session, attributes

from app.utils.datetime import as_naive_utc, utcnow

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


def _anotar_shares(session: Session, _flush_context: Any, _instances: Any) -> None:
    """`before_flush`: anota los `TeamShare` que estrechan o alargan.

    Solo anota en `session.info`; la escritura en Valkey la hace el
    `after_commit` (inv-3f617d0b). Se lee la historia antes de que el flush la
    consuma, y dentro de `no_autoflush` para no disparar otro flush.
    """
    from app.models.team import TeamShare

    revocar: set[tuple[UUID, UUID, str]] = session.info.setdefault(
        _SHARES_REVOCAR, set()
    )
    reescribir: set[tuple[UUID, UUID]] = session.info.setdefault(
        _SHARES_REESCRIBIR, set()
    )
    with session.no_autoflush:
        for obj in session.dirty:
            if not isinstance(obj, TeamShare):
                continue
            if not session.is_modified(obj, include_collections=False):
                continue
            accion = _clasificar_share(obj)
            if accion is None:
                continue
            par = (_clave_anterior(obj, "team_id"), _clave_anterior(obj, "member_id"))
            if accion == "rewrite":
                reescribir.add(par)
            else:
                revocar.add((*par, accion))
        # Si el mismo share se revoca y se reescribe, gana revocar.
        revocados = {(team_id, member_id) for team_id, member_id, _ in revocar}
        reescribir -= revocados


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

    - Para **revocar** (`solo_vigentes=False`) no se filtra por vigencia de la
      membresía: un miembro vencido puede conservar un token emitido antes de
      vencer, y revocar de más evita huecos en el límite.
    - Para **reescribir** (`solo_vigentes=True`) solo cuentan las membresías
      vigentes (`expires_at` nulo o futuro): a nadie más le corresponde una
      ventana nueva.
    """
    from sqlalchemy import select

    from app.models.team import TeamMember
    from app.utils.datetime import is_within

    miembros = TeamMember.__table__
    sharer = None
    if member_id is not None:
        sharer = conn.execute(
            select(miembros.c.user_id).where(
                miembros.c.id == member_id, miembros.c.team_id == team_id
            )
        ).scalar()
    momento = now or utcnow()
    return {
        user_id
        for user_id, vence in conn.execute(
            select(miembros.c.user_id, miembros.c.expires_at).where(
                miembros.c.team_id == team_id
            )
        )
        if user_id is not None
        and user_id != sharer
        and (not solo_vigentes or is_within(vence, momento))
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
) -> set[UUID]:
    """La **única** función que revoca shares de Teams en Valkey.

    Revoca los data tokens de sesión de quienes recibían lo que comparte
    `member_id` en `team_id` (todo el team si `member_id` es None): para cada
    viewer, `store.revoke_all_for_subject(viewer, SESSION, mark_revoked=reason)`,
    que borra sus hashes y deja `dt:scope:<ref>:revoked` → `reason` con TTL
    `revoked_marker_ttl()` en la misma pipeline. `reason` es `"paused"`,
    `"revoked"` o `"shortened"`.

    **Solo se invoca desde el `after_commit`** de este módulo
    (`_revocar_lo_anotado`), con lo que `before_flush` anotó en
    `session.info`. Nunca antes del commit (inv-3f617d0b): ni desde servicios,
    endpoints, `before_flush` ni `after_flush`. 05f añade el outbox sin
    cambiar esta firma.

    Lee los viewers con su propia conexión sobre `bind` (la sesión ya no tiene
    transacción tras el commit, como en `_revocar_lo_anotado`). Si `bind` es
    None usa el engine de la aplicación. `bind` puede ser un engine (se abre una
    conexión) o una conexión ya abierta.

    Los viewers salen de `viewers_del_share` sin filtrar por vigencia y siempre
    por `team_id`: nunca nadie de otra marca (inv-92f86dc3).

    Best effort: el cambio ya está confirmado en Postgres. Si la lectura o
    Valkey fallan se loguea y se sigue —el peor caso es que el token viejo viva
    hasta su caducidad— y nunca se propaga. Devuelve los viewers revocados.
    """
    from app.services.scope_store import ScopePurpose

    extra = {
        "team_id": str(team_id),
        "member_id": str(member_id) if member_id is not None else None,
        "reason": reason,
    }
    try:
        if bind is None:
            from app.db.session import engine as bind
        if hasattr(bind, "connect"):
            with bind.connect() as conn:
                viewers = viewers_del_share(conn, team_id, member_id)
        else:
            viewers = viewers_del_share(bind, team_id, member_id)
        store = _obtener_store()
    except Exception:
        logger.exception("share_revocation_failed", extra={"extra_data": extra})
        return set()

    revocados: set[UUID] = set()
    for viewer in viewers:
        try:
            store.revoke_all_for_subject(
                viewer, ScopePurpose.SESSION, mark_revoked=reason
            )
        except Exception:
            logger.exception("share_revocation_failed", extra={"extra_data": extra})
            continue
        revocados.add(viewer)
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
    if shares_revocar or shares_reescribir:
        _revocar_shares_anotados(session, shares_revocar, shares_reescribir)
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
) -> None:
    """Shares de Teams anotados en `before_flush`: primero revocar, luego
    reescribir. Revocar gana: un share que se revoca no se reescribe."""
    try:
        bind = session.get_bind()
    except Exception:
        logger.exception("share_revocation_failed")
        return
    revocados = set()
    for team_id, member_id, reason in revocar:
        revoke_shares_for(team_id, member_id, reason=reason, bind=bind)
        revocados.add((team_id, member_id))
    rewrite_shared_windows(set(reescribir) - revocados, bind=bind)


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
