"""
Servicio de lógica de negocio para Teams.

Maneja transacciones, validaciones de roles y reglas de visibilidad default.
"""

from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models.team import (
    MembershipEndReason,
    Team,
    TeamInvite,
    TeamMember,
    TeamShare,
    TeamVisibilityRule,
)
from app.models.user import User
from app.schemas.team import (
    AccessMode,
    ShareStatus,
    TeamCreate,
    TeamMemberUpdate,
    TeamRole,
    TeamStatus,
    TeamType,
    TeamUpdate,
    VisibilityRuleCreate,
    VisibilityRuleUpdate,
)
from app.services.team_membership_filters import (
    active_member_filter,
    not_ended_filter,
)
from app.utils.datetime import is_within, utcnow

ROLE_HIERARCHY = {
    TeamRole.OWNER: 100,
    TeamRole.ADMIN: 80,
    TeamRole.MEMBER: 60,
    TeamRole.EMPLOYEE: 60,
    TeamRole.DEPENDENT: 40,
    TeamRole.VIEWER: 30,
    TeamRole.EMERGENCY_CONTACT: 30,
    TeamRole.GUEST: 20,
}

ADMIN_OR_OWNER_ROLES = {TeamRole.OWNER, TeamRole.ADMIN}

# Código de error estable para cualquier intento de cruzar cuentas (marcas).
TENANT_MISMATCH = "TENANT_MISMATCH"
MEMBERSHIP_EXPIRED = "MEMBERSHIP_EXPIRED"
MEMBERSHIP_EXPIRED_REINVITE = "MEMBERSHIP_EXPIRED_REINVITE"


def _get_role_level(role: TeamRole) -> int:
    return ROLE_HIERARCHY.get(role, 0)


def can_manage_team(role: TeamRole) -> bool:
    return role in ADMIN_OR_OWNER_ROLES


def can_invite_members(role: TeamRole) -> bool:
    return role in ADMIN_OR_OWNER_ROLES


def can_manage_visibility_rules(role: TeamRole) -> bool:
    return role in ADMIN_OR_OWNER_ROLES


def can_delete_team(role: TeamRole) -> bool:
    return role == TeamRole.OWNER


def can_suspend_team(role: TeamRole) -> bool:
    """Suspender corta todo lo compartido del team (NEXUS-S3-05b2): solo OWNER."""
    return role == TeamRole.OWNER


def get_user_permissions(role: TeamRole) -> dict[str, bool]:
    return {
        "can_manage_team": can_manage_team(role),
        "can_invite_members": can_invite_members(role),
        "can_manage_visibility_rules": can_manage_visibility_rules(role),
        "can_view_members": True,
        "can_delete_team": can_delete_team(role),
    }


def _get_default_visibility_rules(team_type: TeamType) -> list[dict]:
    """Retorna reglas de visibilidad default según el tipo de team."""
    if team_type == TeamType.FAMILY:
        return [
            {
                "subject_role": TeamRole.MEMBER.value,
                "viewer_role": TeamRole.OWNER.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
            {
                "subject_role": TeamRole.MEMBER.value,
                "viewer_role": TeamRole.ADMIN.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
            {
                "subject_role": TeamRole.DEPENDENT.value,
                "viewer_role": TeamRole.OWNER.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
            {
                "subject_role": TeamRole.DEPENDENT.value,
                "viewer_role": TeamRole.ADMIN.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
        ]
    elif team_type == TeamType.FRIENDS:
        return [
            {
                "subject_role": TeamRole.MEMBER.value,
                "viewer_role": TeamRole.OWNER.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
            {
                "subject_role": TeamRole.MEMBER.value,
                "viewer_role": TeamRole.ADMIN.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
        ]
    elif team_type == TeamType.WORKFORCE:
        return [
            {
                "subject_role": TeamRole.EMPLOYEE.value,
                "viewer_role": TeamRole.ADMIN.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
            {
                "subject_role": TeamRole.EMPLOYEE.value,
                "viewer_role": TeamRole.OWNER.value,
                "access_mode": AccessMode.ALWAYS.value,
            },
        ]
    elif team_type == TeamType.EMERGENCY:
        return [
            {
                "subject_role": TeamRole.MEMBER.value,
                "viewer_role": TeamRole.OWNER.value,
                "access_mode": AccessMode.EMERGENCY_ONLY.value,
            },
            {
                "subject_role": TeamRole.MEMBER.value,
                "viewer_role": TeamRole.EMERGENCY_CONTACT.value,
                "access_mode": AccessMode.EMERGENCY_ONLY.value,
            },
        ]
    return []


def _team_vencido(team: Team, now: Optional[datetime] = None) -> bool:
    """Definición única de «team vencido»: status EXPIRED, o un `expires_at`
    que ya pasó (`is_within` compara en UTC naive)."""
    if team.status == TeamStatus.EXPIRED.value:
        return True
    return team.expires_at is not None and not is_within(
        team.expires_at, now if now is not None else utcnow()
    )


class TeamService:
    """Servicio para operaciones de Teams."""

    @staticmethod
    def create_team(
        db: Session,
        payload: TeamCreate,
        user: User,
        account_id: UUID,
    ) -> Team:
        """
        Crea un team con el usuario como OWNER y reglas de visibilidad default.
        Operación transaccional.
        """
        now = utcnow()
        team = Team(
            account_id=account_id,
            name=payload.name,
            type=payload.type.value,
            status=TeamStatus.ACTIVE.value,
            timezone=payload.timezone,
            expires_at=payload.expires_at,
            auto_delete_at=payload.auto_delete_at,
            team_metadata=payload.metadata,
            created_by_user_id=user.id,
            created_at=now,
            updated_at=now,
        )
        db.add(team)
        db.flush()

        owner_member = TeamMember(
            team_id=team.id,
            user_id=user.id,
            role=TeamRole.OWNER.value,
            joined_at=now,
            member_metadata={},
        )
        db.add(owner_member)

        default_rules = _get_default_visibility_rules(payload.type)
        for rule_data in default_rules:
            rule = TeamVisibilityRule(
                team_id=team.id,
                subject_role=rule_data["subject_role"],
                viewer_role=rule_data["viewer_role"],
                access_mode=rule_data["access_mode"],
                is_active=True,
                rule_metadata={},
                created_at=now,
                updated_at=now,
            )
            db.add(rule)

        db.commit()
        db.refresh(team)
        return team

    @staticmethod
    def get_team(db: Session, team_id: UUID) -> Optional[Team]:
        return db.query(Team).filter(Team.id == team_id).first()

    @staticmethod
    def get_team_or_404(db: Session, team_id: UUID) -> Team:
        team = TeamService.get_team(db, team_id)
        if not team:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Team no encontrado",
            )
        return team

    @staticmethod
    def get_user_membership(
        db: Session, team_id: UUID, user_id: UUID
    ) -> Optional[TeamMember]:
        """Membresía vigente (`active_member_filter()`) del usuario en el team."""
        return (
            db.query(TeamMember)
            .filter(
                TeamMember.team_id == team_id,
                TeamMember.user_id == user_id,
                active_member_filter(),
            )
            .first()
        )

    @staticmethod
    def get_not_ended_membership(
        db: Session, team_id: UUID, user_id: UUID
    ) -> Optional[TeamMember]:
        """Membresía no terminada (`not_ended_filter()`) del usuario en el team.

        La usan aceptar invitaciones y el PATCH de membresía para localizar
        también una membresía vencida que aún no se ha terminado.
        """
        return (
            db.query(TeamMember)
            .filter(
                TeamMember.team_id == team_id,
                TeamMember.user_id == user_id,
                not_ended_filter(),
            )
            .first()
        )

    @staticmethod
    def require_membership(db: Session, team_id: UUID, user_id: UUID) -> TeamMember:
        member = TeamService.get_user_membership(db, team_id, user_id)
        if member is not None:
            return member
        # Reloj de la membresía (NEXUS-S3-02): vencida sin terminar cuenta como
        # no-miembro y conserva el código estable `MEMBERSHIP_EXPIRED`.
        if TeamService.get_not_ended_membership(db, team_id, user_id) is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=MEMBERSHIP_EXPIRED,
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No eres miembro de este team",
        )

    @staticmethod
    def require_role(
        db: Session, team_id: UUID, user_id: UUID, allowed_roles: set[TeamRole]
    ) -> TeamMember:
        member = TeamService.require_membership(db, team_id, user_id)
        if TeamRole(member.role) not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Se requiere uno de los siguientes roles: {', '.join(r.value for r in allowed_roles)}",
            )
        return member

    @staticmethod
    def require_same_account(db: Session, team: Team, user: User) -> None:
        """Aislamiento de tenant: el usuario debe operar desde la misma cuenta
        comercial (marca) dueña del team. Se resuelve con la organización
        activa del usuario, así que cambiar de organización a una de otra
        cuenta también corta el acceso de gestión."""
        if TeamService.resolve_account_id(db, user.organization_id) != team.account_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=TENANT_MISMATCH,
            )

    @staticmethod
    def require_role_in_tenant(
        db: Session, team_id: UUID, user: User, allowed_roles: set[TeamRole]
    ) -> TeamMember:
        """require_role + aislamiento de tenant. Toda operación de gestión
        (invitaciones, roles, reglas de visibilidad, estado del team) pasa
        por aquí."""
        member = TeamService.require_role(db, team_id, user.id, allowed_roles)
        team = TeamService.get_team_or_404(db, team_id)
        TeamService.require_same_account(db, team, user)
        return member

    @staticmethod
    def require_active_member_in_tenant_or_404(
        db: Session, team_id: UUID, user: User
    ) -> tuple[Team, TeamMember]:
        """Guardia de lectura para endpoints que no deben revelar si un team
        existe (NEXUS-S3-05e, `GET /teams/{id}/shareable-units`).

        Responde siempre el mismo 404 «Team no encontrado» si:
        - el team no existe;
        - la cuenta (marca) de la organización activa del usuario no es la del
          team (`resolve_account_id`), de modo que nada cruza de marca;
        - el usuario no tiene membresía vigente en el team (no existe, terminó
          o venció, según `active_member_filter()`).

        Un solo código para los cuatro casos: la respuesta no sirve para
        enumerar teams ajenos. No sustituye a `require_membership`, que sigue
        devolviendo 403 en el resto de endpoints."""
        not_found = HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team no encontrado",
        )
        team = TeamService.get_team(db, team_id)
        if team is None:
            raise not_found
        if TeamService.resolve_account_id(db, user.organization_id) != team.account_id:
            raise not_found
        member = TeamService.get_user_membership(db, team_id, user.id)
        if member is None:
            raise not_found
        return team, member

    @staticmethod
    def list_user_teams(
        db: Session,
        user_id: UUID,
        status_filter: Optional[TeamStatus] = None,
        type_filter: Optional[TeamType] = None,
        include_deleted: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[tuple[Team, TeamMember, int]], int]:
        """Lista teams donde el usuario tiene membresía vigente. Retorna (items, total)."""
        from sqlalchemy import func

        member_count_subq = (
            db.query(
                TeamMember.team_id,
                func.count(TeamMember.id).label("member_count"),
            )
            .filter(active_member_filter())
            .group_by(TeamMember.team_id)
            .subquery()
        )

        query = (
            db.query(Team, TeamMember, member_count_subq.c.member_count)
            .join(TeamMember, Team.id == TeamMember.team_id)
            .outerjoin(member_count_subq, Team.id == member_count_subq.c.team_id)
            .filter(TeamMember.user_id == user_id, active_member_filter())
        )

        if not include_deleted:
            query = query.filter(Team.status != TeamStatus.DELETED.value)

        if status_filter:
            query = query.filter(Team.status == status_filter.value)

        if type_filter:
            query = query.filter(Team.type == type_filter.value)

        total = query.count()
        offset = (page - 1) * page_size
        items = (
            query.order_by(Team.created_at.desc()).offset(offset).limit(page_size).all()
        )

        return items, total

    @staticmethod
    def update_team(
        db: Session,
        team: Team,
        payload: TeamUpdate,
        actor_id: Optional[UUID] = None,
    ) -> Team:
        """Actualiza un team. Si el team está vencido (`_team_vencido`) y el
        payload trae `expires_at`, primero depura (`purge_team`) y después
        aplica la fecha, en la misma transacción. Un team EXPIRED con un
        `expires_at` futuro revive como ACTIVE; uno SUSPENDED se queda
        SUSPENDED (solo `/activate` levanta una suspensión). Con un team
        vigente no se depura nada."""
        if team.status == TeamStatus.DELETED.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se puede actualizar un team eliminado",
            )

        now = utcnow()
        if payload.expires_at is not None and _team_vencido(team, now):
            TeamService.purge_team(db, team, actor_id=actor_id)
            if team.status == TeamStatus.EXPIRED.value and is_within(
                payload.expires_at, now
            ):
                team.status = TeamStatus.ACTIVE.value

        if payload.name is not None:
            team.name = payload.name
        if payload.timezone is not None:
            team.timezone = payload.timezone
        if payload.expires_at is not None:
            team.expires_at = payload.expires_at
        if payload.auto_delete_at is not None:
            team.auto_delete_at = payload.auto_delete_at
        if payload.metadata is not None:
            team.team_metadata = payload.metadata

        team.updated_at = now
        db.commit()
        db.refresh(team)
        return team

    @staticmethod
    def suspend_team(db: Session, team: Team, actor_id: Optional[UUID] = None) -> Team:
        """Suspende un team activo. Depura (`purge_team`) en la misma
        transacción, antes del único `commit` que cambia el status."""
        if team.status != TeamStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Solo se pueden suspender teams activos",
            )
        TeamService.purge_team(db, team, actor_id=actor_id)
        team.status = TeamStatus.SUSPENDED.value
        team.updated_at = utcnow()
        db.commit()
        db.refresh(team)
        return team

    @staticmethod
    def activate_team(
        db: Session,
        team: Team,
        new_expires_at: Optional[datetime] = None,
        actor_id: Optional[UUID] = None,
    ) -> Team:
        """Reactiva un team. Si no estaba ACTIVE (SUSPENDED o EXPIRED) o está
        vencido por reloj, depura (`purge_team`, idempotente) antes de aplicar
        el nuevo `expires_at` y el status ACTIVE, en un único `commit`: el team
        revive solo con sus OWNER. Activar un team ACTIVE y vigente no depura."""
        if team.status == TeamStatus.DELETED.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se puede reactivar un team eliminado",
            )

        now = utcnow()
        if not is_within(team.expires_at, now) and new_expires_at is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El team ha expirado. Proporciona un nuevo expires_at",
            )

        if team.status != TeamStatus.ACTIVE.value or _team_vencido(team, now):
            TeamService.purge_team(db, team, actor_id=actor_id)

        if new_expires_at:
            team.expires_at = new_expires_at

        team.status = TeamStatus.ACTIVE.value
        team.updated_at = now
        db.commit()
        db.refresh(team)
        return team

    @staticmethod
    def expire_team(db: Session, team: Team, actor_id: Optional[UUID] = None) -> Team:
        """Marca como EXPIRED un team activo cuyo reloj ya venció. Depura
        (`purge_team`) en la misma transacción, antes del único `commit`."""
        now = utcnow()
        if team.status != TeamStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Solo se pueden expirar teams activos",
            )
        if team.expires_at is None or is_within(team.expires_at, now):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="El team aún no ha expirado",
            )
        TeamService.purge_team(db, team, actor_id=actor_id)
        team.status = TeamStatus.EXPIRED.value
        team.updated_at = now
        db.commit()
        db.refresh(team)
        return team

    @staticmethod
    def delete_team(db: Session, team: Team, actor_id: Optional[UUID] = None) -> None:
        """Borrado lógico: depura (`purge_team`) y pasa a DELETED en un único
        `commit`. Nunca hace DELETE de filas (inv-aa3bb2c7)."""
        TeamService.purge_team(db, team, actor_id=actor_id)
        team.status = TeamStatus.DELETED.value
        team.updated_at = utcnow()
        db.commit()

    @staticmethod
    def list_members(db: Session, team_id: UUID) -> list[TeamMember]:
        """Lista solo los miembros vigentes del team (`active_member_filter()`)."""
        return (
            db.query(TeamMember)
            .filter(TeamMember.team_id == team_id, active_member_filter())
            .order_by(TeamMember.joined_at)
            .all()
        )

    @staticmethod
    def resolve_account_id(db: Session, organization_id: UUID) -> UUID:
        """Cuenta comercial dueña de una organización. Mismo fallback que
        create_team: si la organización no existe (dato inconsistente), trata
        su id como si fuera ya el account_id en vez de fallar."""
        from app.models.organization import Organization

        # `db.get` usa el identity map: si la organización ya se cargó en la
        # sesión (p. ej. `list_shareable_units`), no hay otra consulta.
        org = db.get(Organization, organization_id)
        return org.account_id if org else organization_id

    @staticmethod
    def update_member(
        db: Session,
        member: TeamMember,
        payload: TeamMemberUpdate,
        actor_role: TeamRole,
        actor_id: Optional[UUID] = None,
    ) -> TeamMember:
        if not is_within(member.expires_at, utcnow()):
            TeamService.end_membership(
                db,
                member,
                MembershipEndReason.MEMBERSHIP_EXPIRED,
                actor_id=actor_id,
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=MEMBERSHIP_EXPIRED_REINVITE,
            )

        target_role = TeamRole(member.role)

        if payload.role is not None and payload.role != target_role:
            if target_role == TeamRole.OWNER:
                owner_count = (
                    db.query(TeamMember)
                    .filter(
                        TeamMember.team_id == member.team_id,
                        TeamMember.role == TeamRole.OWNER.value,
                        active_member_filter(),
                    )
                    .count()
                )
                if owner_count <= 1:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="No se puede degradar al último OWNER",
                    )

            if actor_role == TeamRole.ADMIN:
                if target_role == TeamRole.OWNER:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Un ADMIN no puede modificar a un OWNER",
                    )
                if payload.role == TeamRole.OWNER:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Un ADMIN no puede promover a OWNER",
                    )

            member.role = payload.role.value

        if payload.metadata is not None:
            member.member_metadata = payload.metadata

        if payload.expires_at is not None or payload.clear_expires_at:
            if actor_role == TeamRole.ADMIN and target_role == TeamRole.OWNER:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Un ADMIN no puede modificar a un OWNER",
                )
            member.expires_at = None if payload.clear_expires_at else payload.expires_at

        db.commit()
        db.refresh(member)
        return member

    @staticmethod
    def end_membership(
        db: Session,
        member: TeamMember,
        reason: MembershipEndReason | str,
        actor_id: Optional[UUID] = None,
        *,
        flush: bool = True,
    ) -> TeamMember:
        """Termina una membresía sin borrarla (NEXUS-S3-05b1, inv-aa3bb2c7).

        Pone `ended_at=utcnow()` (naive UTC) y `ended_reason`, y pasa a
        `'revoked'` los shares del miembro con `status != 'revoked'` vía ORM
        para que `session_revocation` (`before_flush` → `revocation_outbox` →
        `after_commit`) revoque tanto al miembro como a los viewers de sus
        shares sin escribir nunca en Valkey desde aquí. Hace `flush` y no
        `commit` (el commit es de quien lo llama). Idempotente: si `ended_at`
        ya tiene valor, no hace nada.

        Con `flush=False` deja los cambios pendientes para que quien la llama
        (p. ej. `purge_team`) los confirme todos en un único `db.flush()`.
        """
        reason_value = MembershipEndReason(reason).value
        if member.ended_at is not None:
            return member

        now = utcnow()
        # Consultar los shares antes de mutar `member` evita un autoflush
        # intermedio y permite flushear todo junto en un solo `db.flush()`.
        live_shares = (
            db.query(TeamShare)
            .filter(
                TeamShare.team_id == member.team_id,
                TeamShare.member_id == member.id,
                TeamShare.status != ShareStatus.REVOKED.value,
            )
            .all()
        )
        member.ended_at = now
        member.ended_reason = reason_value
        for share in live_shares:
            share.status = ShareStatus.REVOKED.value
            share.updated_at = now
        if flush:
            db.flush()
        return member

    @staticmethod
    def purge_team(db: Session, team: Team, actor_id: Optional[UUID] = None) -> None:
        """Depura un team para que solo sigan sus OWNER (NEXUS-S3-05b2).

        La usan suspender, vencer, borrar y revivir (activar o PATCH sobre un
        team vencido):

        1. Termina con `end_membership(..., TEAM_PURGED)` cada membresía no
           terminada (`not_ended_filter()`) cuyo rol no es OWNER. Los OWNER
           conservan su membresía.
        2. Pasa a `'revoked'` todos los shares del team con `status !=
           'revoked'`, también los de los OWNER.
        3. Desactiva (`is_active=False`) las invitaciones activas del team.
        4. Un solo `db.flush()`; sin `commit`, sin DELETE y sin tocar Valkey:
           `session_revocation` (before_flush → `revocation_outbox` →
           after_commit) revoca tras el commit de quien la llama
           (inv-aa3bb2c7, inv-3f617d0b).

        Idempotente: una segunda llamada no encuentra nada que cambiar y no
        inserta filas en el outbox.
        """
        now = utcnow()
        # Todas las lecturas van antes de mutar nada para no provocar autoflush
        # intermedios; `no_autoflush` cubre la consulta interna de
        # `end_membership`, así todo sale en el único `flush` del final.
        with db.no_autoflush:
            members = (
                db.query(TeamMember)
                .filter(
                    TeamMember.team_id == team.id,
                    not_ended_filter(),
                    TeamMember.role != TeamRole.OWNER.value,
                )
                .all()
            )
            live_shares = (
                db.query(TeamShare)
                .filter(
                    TeamShare.team_id == team.id,
                    TeamShare.status != ShareStatus.REVOKED.value,
                )
                .all()
            )
            active_invites = (
                db.query(TeamInvite)
                .filter(TeamInvite.team_id == team.id, TeamInvite.is_active.is_(True))
                .all()
            )

            for member in members:
                TeamService.end_membership(
                    db,
                    member,
                    MembershipEndReason.TEAM_PURGED,
                    actor_id=actor_id,
                    flush=False,
                )
            for share in live_shares:
                if share.status != ShareStatus.REVOKED.value:
                    share.status = ShareStatus.REVOKED.value
                    share.updated_at = now
            for invite in active_invites:
                invite.is_active = False

        db.flush()

    @staticmethod
    def remove_member(
        db: Session, member: TeamMember, actor_id: UUID, actor_role: TeamRole
    ) -> None:
        target_role = TeamRole(member.role)

        if target_role == TeamRole.OWNER:
            owner_count = (
                db.query(TeamMember)
                .filter(
                    TeamMember.team_id == member.team_id,
                    TeamMember.role == TeamRole.OWNER.value,
                    active_member_filter(),
                )
                .count()
            )
            if owner_count <= 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No se puede remover al último OWNER",
                )

        is_self_removal = member.user_id == actor_id
        if not is_self_removal:
            if actor_role == TeamRole.ADMIN and target_role == TeamRole.OWNER:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Un ADMIN no puede remover a un OWNER",
                )

        reason = (
            MembershipEndReason.LEFT if is_self_removal else MembershipEndReason.REMOVED
        )
        TeamService.end_membership(db, member, reason, actor_id=actor_id)
        db.commit()

    @staticmethod
    def get_member_or_404(db: Session, team_id: UUID, member_id: UUID) -> TeamMember:
        """Busca una membresía no terminada (`not_ended_filter()`).

        Devuelve 404 si no existe o si ya fue terminada (`ended_at IS NOT NULL`).
        """
        member = (
            db.query(TeamMember)
            .filter(
                TeamMember.id == member_id,
                TeamMember.team_id == team_id,
                not_ended_filter(),
            )
            .first()
        )
        if not member:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Miembro no encontrado",
            )
        return member

    @staticmethod
    def list_visibility_rules(
        db: Session, team_id: UUID, active_only: bool = False
    ) -> list[TeamVisibilityRule]:
        query = db.query(TeamVisibilityRule).filter(
            TeamVisibilityRule.team_id == team_id
        )
        if active_only:
            query = query.filter(TeamVisibilityRule.is_active == True)  # noqa: E712
        return query.order_by(TeamVisibilityRule.created_at).all()

    @staticmethod
    def create_visibility_rule(
        db: Session, team: Team, payload: VisibilityRuleCreate
    ) -> TeamVisibilityRule:
        if team.status != TeamStatus.ACTIVE.value:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Solo se pueden crear reglas en teams activos",
            )

        now = utcnow()
        schedule_dict = None
        if payload.schedule:
            schedule_dict = payload.schedule.model_dump()

        rule = TeamVisibilityRule(
            team_id=team.id,
            subject_role=payload.subject_role.value,
            viewer_role=payload.viewer_role.value,
            access_mode=payload.access_mode.value,
            schedule=schedule_dict,
            is_active=payload.is_active,
            rule_metadata=payload.metadata,
            created_at=now,
            updated_at=now,
        )
        db.add(rule)
        db.commit()
        db.refresh(rule)
        return rule

    @staticmethod
    def get_visibility_rule_or_404(
        db: Session, team_id: UUID, rule_id: UUID
    ) -> TeamVisibilityRule:
        rule = (
            db.query(TeamVisibilityRule)
            .filter(
                TeamVisibilityRule.id == rule_id,
                TeamVisibilityRule.team_id == team_id,
            )
            .first()
        )
        if not rule:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Regla de visibilidad no encontrada",
            )
        return rule

    @staticmethod
    def update_visibility_rule(
        db: Session,
        rule: TeamVisibilityRule,
        payload: VisibilityRuleUpdate,
    ) -> TeamVisibilityRule:
        from app.schemas.team import AccessMode

        if payload.subject_role is not None:
            rule.subject_role = payload.subject_role.value
        if payload.viewer_role is not None:
            rule.viewer_role = payload.viewer_role.value
        if payload.access_mode is not None:
            rule.access_mode = payload.access_mode.value
            if payload.access_mode == AccessMode.ALWAYS:
                rule.schedule = None
        if payload.schedule is not None:
            rule.schedule = payload.schedule.model_dump()
        elif payload.access_mode == AccessMode.ALWAYS:
            rule.schedule = None
        if payload.is_active is not None:
            rule.is_active = payload.is_active
        if payload.metadata is not None:
            rule.rule_metadata = payload.metadata

        effective_mode = AccessMode(rule.access_mode)
        if effective_mode == AccessMode.SCHEDULED and not rule.schedule:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="schedule es requerido cuando access_mode es SCHEDULED",
            )

        rule.updated_at = utcnow()
        db.commit()
        db.refresh(rule)
        return rule

    @staticmethod
    def set_visibility_rule_active(
        db: Session, rule: TeamVisibilityRule, is_active: bool
    ) -> TeamVisibilityRule:
        rule.is_active = is_active
        rule.updated_at = utcnow()
        db.commit()
        db.refresh(rule)
        return rule

    @staticmethod
    def delete_visibility_rule(db: Session, rule: TeamVisibilityRule) -> None:
        db.delete(rule)
        db.commit()
