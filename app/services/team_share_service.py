"""Fuentes que cada miembro comparte con un team (NEXUS-S2-02).

DERECHOS
========
- Declarar qué se comparte es del propio miembro: nadie comparte en nombre de
  otro.
- Compartir un vehículo exige además ser `owner` (≡ maestro, ver
  `User.is_owner_of`) con membresía activa en la organización dueña de la
  unidad, y que esa organización pertenezca a la misma cuenta (marca) que el
  team. Un `member` de la organización que solo tiene la unidad concedida en
  `user_units` no la puede reexponer a un team.
- Un OWNER/ADMIN del team puede pausar o revocar lo que comparte cualquiera
  (moderación), pero no reactivarlo ni alargar su vigencia: eso vuelve a ser
  decisión de quien comparte, y reactivar un vehículo repite la verificación
  de dueño, porque los derechos pudieron perderse mientras estaba pausado.
- `revoked` es terminal.
"""

from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.organization import Organization
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.unit_profile import UnitProfile
from app.models.user import User
from app.models.vehicle_profile import VehicleProfile
from app.schemas.team import (
    ShareSourceType,
    ShareStatus,
    TeamRole,
    TeamShareCreate,
    TeamShareUpdate,
    TeamStatus,
)
from app.services.team_membership_filters import active_member_filter
from app.services.team_service import (
    ADMIN_OR_OWNER_ROLES,
    MEMBERSHIP_EXPIRED,
    TeamService,
)
from app.utils.datetime import as_naive_utc, is_within, utcnow

# Códigos de error estables para los clientes.
SHARE_REQUIRES_SELF = "SHARE_REQUIRES_SELF"
VEHICLE_SHARE_REQUIRES_ORG_OWNER = "VEHICLE_SHARE_REQUIRES_ORG_OWNER"
SHARE_ALREADY_EXISTS = "SHARE_ALREADY_EXISTS"
SHARE_REVOKED = "SHARE_REVOKED"
SHARE_MODERATION_ONLY = "SHARE_MODERATION_ONLY"
TEAM_EXPIRED = "TEAM_EXPIRED"


def effective_expires_at(
    team: Team, member: TeamMember, share: TeamShare
) -> Optional[datetime]:
    """Reloj de tres niveles (NEXUS-S3-02): la vigencia efectiva de un
    compartir es la menor entre la del team, la de la membresía y la del
    propio share. `None` en cualquiera de ellos es «sin límite»; si los tres
    son `None`, no hay caducidad.

    Función pura: no consulta la base ni el reloj. Compara en UTC naive pero
    devuelve el valor original, para que la respuesta conserve el formato de
    `expires_at` y `membership_expires_at`."""
    candidatos = [
        m
        for m in (team.expires_at, member.expires_at, share.expires_at)
        if m is not None
    ]
    return min(candidatos, key=as_naive_utc) if candidatos else None


def is_effective(
    team: Team,
    member: TeamMember,
    share: TeamShare,
    now: Optional[datetime] = None,
) -> bool:
    """¿El team recibe hoy esta fuente?"""
    if share.status != ShareStatus.ACTIVE.value:
        return False
    if share.source_type != ShareSourceType.VEHICLE.value:
        return False
    if member.ended_at is not None:
        return False
    return is_within(effective_expires_at(team, member, share), now)


def _derecho_a_compartir(
    unit_deleted_at: Optional[datetime],
    unit_account_id: Optional[UUID],
    team_account_id: Optional[UUID],
    sharer_role: Optional[str],
    sharer_status: Optional[str],
) -> bool:
    """Núcleo puro de la regla de «quién puede compartir» (NEXUS-S3-05b3).

    No toca el ORM ni la base: recibe los valores ya resueltos, de modo que la
    misma regla se puede evaluar con los valores de antes de un cambio
    (`history.deleted` en `before_flush`) y con los de después, sin depender
    de `user.organization_memberships`, que puede estar desfasado.

    - `unit_deleted_at`: `deleted_at` de la unidad (no None ⇒ borrada).
    - `unit_account_id`: cuenta (marca) de la organización dueña de la unidad.
    - `team_account_id`: cuenta (marca) del team.
    - `sharer_role` / `sharer_status`: `role` y `status` de la membresía de
      quien comparte en esa organización; `None` si no tiene membresía.

    Es la misma semántica que `can_share_unit` (y que `User.is_owner_of`)."""
    if unit_deleted_at is not None:
        return False
    if unit_account_id is None or unit_account_id != team_account_id:
        return False
    return (
        sharer_role == OrganizationRole.OWNER.value
        and sharer_status == MembershipStatus.ACTIVE.value
    )


def _membresia_en(user: User, organization_id: UUID) -> Optional[OrganizationUser]:
    """Primera membresía de `user` en `organization_id`, con el mismo recorrido
    que `User.is_owner_of`; `None` si no la tiene."""
    for membership in user.organization_memberships:
        if membership.organization_id == organization_id:
            return membership
    return None


def can_share_unit(db: Session, team: Team, user: User, unit: Optional[Unit]) -> bool:
    """Única fuente de verdad de «quién puede compartir» un vehículo con un team
    (NEXUS-S3-05e). La usan el POST de shares y `GET /teams/{id}/shareable-units`,
    para que la app ofrezca exactamente lo que el servidor acepta.

    Devuelve True solo si se cumplen las tres condiciones:

    1. la unidad existe y no está borrada (`deleted_at is None`);
    2. su organización pertenece a la misma cuenta (marca) que el team
       (`TeamService.resolve_account_id`), de modo que nada cruza de marca;
    3. `user` es owner con membresía activa en esa organización
       (`User.is_owner_of`).

    No mira `is_master` ni `user_units`: tener una unidad concedida no da
    derecho a reexponerla. Solo lee; no escribe ni lanza HTTPException. Para
    traducir un False a 404 o 403 está `TeamShareService._require_vehicle_rights`."""
    if unit is None or unit.deleted_at is not None:
        # Atajo: evita resolver la cuenta de una unidad que no se puede
        # compartir; `_derecho_a_compartir` daría el mismo False.
        return False
    membership = _membresia_en(user, unit.organization_id)
    return _derecho_a_compartir(
        unit_deleted_at=unit.deleted_at,
        unit_account_id=TeamService.resolve_account_id(db, unit.organization_id),
        team_account_id=team.account_id,
        sharer_role=membership.role if membership is not None else None,
        sharer_status=membership.status if membership is not None else None,
    )


class TeamShareService:
    @staticmethod
    def _live_shares(db: Session, team_id: UUID, member_id: UUID):
        return (
            db.query(TeamShare)
            .join(TeamMember, TeamMember.id == TeamShare.member_id)
            .filter(
                TeamShare.team_id == team_id,
                TeamShare.member_id == member_id,
                TeamShare.status != ShareStatus.REVOKED.value,
                active_member_filter(),
            )
        )

    @staticmethod
    def _require_vehicle_rights(db: Session, team: Team, unit_id: UUID, user: User):
        """Aplica `can_share_unit` al POST (crear) y al PATCH (reactivar) y
        devuelve la unidad si se puede compartir.

        La decisión es solo de `can_share_unit`; aquí únicamente se elige el
        código del rechazo. Misma respuesta 404 para «no existe», «está
        borrada» y «es de otra marca»: el código no debe servir para enumerar
        unidades ajenas. Cualquier otro rechazo es 403
        `VEHICLE_SHARE_REQUIRES_ORG_OWNER`."""
        unit = db.get(Unit, unit_id)
        if can_share_unit(db, team, user, unit):
            return unit
        if (
            unit is None
            or unit.deleted_at is not None
            or TeamService.resolve_account_id(db, unit.organization_id)
            != team.account_id
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Unidad no encontrada"
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=VEHICLE_SHARE_REQUIRES_ORG_OWNER,
        )

    @staticmethod
    def list_shareable_units(
        db: Session, team: Team, user: User
    ) -> list[tuple[Unit, Optional[str]]]:
        """Unidades que `user` puede compartir hoy en `team`, con su placa
        (NEXUS-S3-05e, `GET /teams/{id}/shareable-units`).

        Una sola consulta: unidades vivas de organizaciones de la cuenta del
        team donde `user` es `owner` con membresía `ACTIVE` (mismo criterio que
        `User.is_owner_of`), placa por outerjoin a `unit_profile` →
        `vehicle_profile`, y sin las que ya tienen en este team un share de
        vehículo no revocado de cualquier miembro. Orden `name, id`.

        Cada fila pasa además por `can_share_unit`, para que el listado y el
        POST no puedan divergir aunque la consulta y la regla cambien por
        separado. Las organizaciones vienen en la misma consulta, así que ese
        filtro no consulta la base por fila (no hay N+1)."""
        es_miembro_activo = exists(
            select(1).where(
                TeamMember.team_id == team.id,
                TeamMember.user_id == user.id,
                active_member_filter(),
            )
        )
        share_vivo = exists(
            select(1)
            .select_from(TeamShare)
            .join(TeamMember, TeamMember.id == TeamShare.member_id)
            .where(
                TeamShare.team_id == team.id,
                TeamShare.unit_id == Unit.id,
                TeamShare.source_type == ShareSourceType.VEHICLE.value,
                TeamShare.status != ShareStatus.REVOKED.value,
                active_member_filter(),
            )
        )
        rows = (
            db.query(Unit, VehicleProfile.plate, Organization)
            .join(Organization, Organization.id == Unit.organization_id)
            .join(
                OrganizationUser,
                and_(
                    OrganizationUser.organization_id == Unit.organization_id,
                    OrganizationUser.user_id == user.id,
                    OrganizationUser.role == OrganizationRole.OWNER.value,
                    OrganizationUser.status == MembershipStatus.ACTIVE.value,
                ),
            )
            .outerjoin(UnitProfile, UnitProfile.unit_id == Unit.id)
            .outerjoin(VehicleProfile, VehicleProfile.unit_id == UnitProfile.unit_id)
            .filter(
                Unit.deleted_at.is_(None),
                Organization.account_id == team.account_id,
                es_miembro_activo,
                ~share_vivo,
            )
            .order_by(Unit.name, Unit.id)
            .all()
        )
        return [
            (unit, plate)
            for unit, plate, _org in rows
            if can_share_unit(db, team, user, unit)
        ]

    @staticmethod
    def list_shares(
        db: Session,
        team_id: UUID,
        member_id: Optional[UUID] = None,
        share_status: Optional[ShareStatus] = None,
    ) -> list[tuple[TeamShare, TeamMember]]:
        query = (
            db.query(TeamShare, TeamMember)
            .join(TeamMember, TeamMember.id == TeamShare.member_id)
            .filter(TeamShare.team_id == team_id, active_member_filter())
        )
        if member_id is not None:
            query = query.filter(TeamShare.member_id == member_id)
        if share_status is not None:
            query = query.filter(TeamShare.status == share_status.value)
        return query.order_by(TeamShare.created_at).all()

    @staticmethod
    def get_share_or_404(db: Session, team_id: UUID, share_id: UUID) -> TeamShare:
        share = (
            db.query(TeamShare)
            .filter(TeamShare.id == share_id, TeamShare.team_id == team_id)
            .first()
        )
        if share is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Share no encontrado"
            )
        return share

    @staticmethod
    def create_share(
        db: Session,
        team: Team,
        member: TeamMember,
        payload: TeamShareCreate,
        actor: User,
    ) -> TeamShare:
        # Reloj del team: vencido por estado o por `expires_at`, aunque el job
        # de expiración todavía no haya pasado a `expired`.
        if team.status == TeamStatus.EXPIRED.value or not is_within(team.expires_at):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=TEAM_EXPIRED
            )
        if team.status != TeamStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Solo se puede compartir en teams activos",
            )
        if member.user_id != actor.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=SHARE_REQUIRES_SELF
            )
        # Reloj y estado de la membresía: terminada o vencida cuenta como
        # no-miembro (`active_member_filter()`).
        active_member = (
            db.query(TeamMember)
            .filter(
                TeamMember.id == member.id,
                TeamMember.team_id == team.id,
                active_member_filter(),
            )
            .first()
        )
        if active_member is None:
            if member.ended_at is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No eres miembro de este team",
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=MEMBERSHIP_EXPIRED
            )

        live = TeamShareService._live_shares(db, team.id, member.id)
        if payload.source_type == ShareSourceType.VEHICLE:
            TeamShareService._require_vehicle_rights(db, team, payload.unit_id, actor)
            duplicado = live.filter(TeamShare.unit_id == payload.unit_id).first()
        else:
            duplicado = live.filter(
                TeamShare.source_type == ShareSourceType.NONE.value
            ).first()
        if duplicado is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=SHARE_ALREADY_EXISTS
            )

        now = utcnow()
        share = TeamShare(
            team_id=team.id,
            member_id=member.id,
            source_type=payload.source_type.value,
            unit_id=payload.unit_id,
            expires_at=payload.expires_at,
            status=ShareStatus.ACTIVE.value,
            created_by_user_id=actor.id,
            created_at=now,
            updated_at=now,
        )
        db.add(share)
        try:
            db.commit()
        except IntegrityError:
            # Carrera contra `uq_team_shares_live_unit`.
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=SHARE_ALREADY_EXISTS
            )
        db.refresh(share)
        return share

    @staticmethod
    def update_share(
        db: Session,
        team: Team,
        share: TeamShare,
        payload: TeamShareUpdate,
        actor: User,
        actor_member: TeamMember,
    ) -> TeamShare:
        if share.status == ShareStatus.REVOKED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=SHARE_REVOKED
            )

        # Defensa en profundidad: el actor debe tener membresía vigente.
        active_actor = (
            db.query(TeamMember)
            .filter(
                TeamMember.id == actor_member.id,
                TeamMember.team_id == team.id,
                active_member_filter(),
            )
            .first()
        )
        if active_actor is None:
            if actor_member.ended_at is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No eres miembro de este team",
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=MEMBERSHIP_EXPIRED
            )

        owner_member = (
            db.query(TeamMember)
            .filter(
                TeamMember.id == share.member_id,
                TeamMember.team_id == team.id,
                active_member_filter(),
            )
            .first()
        )
        is_sharer = owner_member is not None and owner_member.user_id == actor.id
        is_manager = TeamRole(active_actor.role) in ADMIN_OR_OWNER_ROLES

        if not is_sharer:
            if not is_manager:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No tienes permisos sobre este share",
                )
            touches_expiry = payload.expires_at is not None or payload.clear_expires_at
            if touches_expiry or payload.status not in (
                ShareStatus.PAUSED,
                ShareStatus.REVOKED,
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=SHARE_MODERATION_ONLY,
                )

        if payload.status is not None and payload.status.value != share.status:
            if (
                payload.status == ShareStatus.ACTIVE
                and share.source_type == ShareSourceType.VEHICLE.value
            ):
                TeamShareService._require_vehicle_rights(db, team, share.unit_id, actor)
            share.status = payload.status.value

        if payload.clear_expires_at:
            share.expires_at = None
        elif payload.expires_at is not None:
            share.expires_at = payload.expires_at

        share.updated_at = utcnow()
        db.commit()
        db.refresh(share)
        return share
