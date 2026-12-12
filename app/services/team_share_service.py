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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.team import Team, TeamMember, TeamShare
from app.models.unit import Unit
from app.models.user import User
from app.schemas.team import (
    ShareSourceType,
    ShareStatus,
    TeamRole,
    TeamShareCreate,
    TeamShareUpdate,
    TeamStatus,
)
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
    return is_within(effective_expires_at(team, member, share), now)


class TeamShareService:
    @staticmethod
    def _live_shares(db: Session, team_id: UUID, member_id: UUID):
        return db.query(TeamShare).filter(
            TeamShare.team_id == team_id,
            TeamShare.member_id == member_id,
            TeamShare.status != ShareStatus.REVOKED.value,
        )

    @staticmethod
    def _require_vehicle_rights(db: Session, team: Team, unit_id: UUID, user: User):
        """La unidad existe, es de la marca del team y `user` es owner de su
        organización. Misma respuesta 404 para «no existe» y «es de otra
        marca»: el código no debe servir para enumerar unidades ajenas."""
        unit = (
            db.query(Unit).filter(Unit.id == unit_id, Unit.deleted_at.is_(None)).first()
        )
        if (
            unit is None
            or TeamService.resolve_account_id(db, unit.organization_id)
            != team.account_id
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Unidad no encontrada"
            )
        if not user.is_owner_of(unit.organization_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=VEHICLE_SHARE_REQUIRES_ORG_OWNER,
            )
        return unit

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
            .filter(TeamShare.team_id == team_id)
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
        # Reloj de la membresía: vencida cuenta como no-miembro.
        if not is_within(member.expires_at):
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

        owner_member = db.get(TeamMember, share.member_id)
        is_sharer = owner_member is not None and owner_member.user_id == actor.id
        is_manager = TeamRole(actor_member.role) in ADMIN_OR_OWNER_ROLES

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
