"""
Modelos para Teams, Members, Visibility Rules, Shares y Emergency Events.

Esquema: team (PostgreSQL)
"""

from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    pass


class Team(SQLModel, table=True):
    """Representa un grupo lógico de usuarios (familia, flotilla, evento, etc.)."""

    __tablename__ = "teams"
    __table_args__ = (
        Index("idx_team_account", "account_id"),
        Index("idx_team_type", "type"),
        Index("idx_team_expires_at", "expires_at"),
        {"schema": "team"},
    )

    id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        )
    )
    account_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("accounts.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    name: str = Field(sa_column=Column(Text, nullable=False))
    type: str = Field(sa_column=Column(Text, nullable=False))
    status: str = Field(
        default="ACTIVE",
        sa_column=Column(Text, nullable=False, server_default=text("'ACTIVE'")),
    )
    timezone: str = Field(
        default="UTC",
        sa_column=Column(Text, nullable=False, server_default=text("'UTC'")),
    )
    expires_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(TIMESTAMP(timezone=True), nullable=True),
    )
    auto_delete_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(TIMESTAMP(timezone=True), nullable=True),
    )
    team_metadata: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(
            "metadata",
            JSONB,
            nullable=False,
            server_default=text("'{}'::jsonb"),
        ),
    )
    created_by_user_id: Optional[UUID] = Field(
        default=None,
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )

    members: list["TeamMember"] = Relationship(back_populates="team")
    visibility_rules: list["TeamVisibilityRule"] = Relationship(back_populates="team")
    invites: list["TeamInvite"] = Relationship(back_populates="team")
    shares: list["TeamShare"] = Relationship(back_populates="team")


class TeamMember(SQLModel, table=True):
    """Representa la pertenencia de un usuario a un team."""

    __tablename__ = "members"
    __table_args__ = (
        Index("idx_team_members_team", "team_id"),
        Index("idx_team_members_user", "user_id"),
        {"schema": "team"},
    )

    id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        )
    )
    team_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("team.teams.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    user_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    role: str = Field(sa_column=Column(Text, nullable=False))
    invited_by_user_id: Optional[UUID] = Field(
        default=None,
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    joined_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )
    # Vigencia de la membresía (NEXUS-S2-02). Reloj propio del miembro: nace
    # de `invites.membership_expires_at` al aceptar y se puede mover después
    # sin tocar la invitación. NULL = sin caducidad.
    expires_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(TIMESTAMP(timezone=True), nullable=True),
    )
    member_metadata: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(
            "metadata",
            JSONB,
            nullable=False,
            server_default=text("'{}'::jsonb"),
        ),
    )

    team: Optional[Team] = Relationship(back_populates="members")
    shares: list["TeamShare"] = Relationship(back_populates="member")


class TeamVisibilityRule(SQLModel, table=True):
    """Define cómo un rol sujeto comparte ubicación con un rol visor."""

    __tablename__ = "visibility_rules"
    __table_args__ = (
        Index("idx_visibility_team", "team_id"),
        Index("idx_visibility_rules_team_active", "team_id", "is_active"),
        {"schema": "team"},
    )

    id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        )
    )
    team_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("team.teams.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    subject_role: str = Field(sa_column=Column(Text, nullable=False))
    viewer_role: str = Field(sa_column=Column(Text, nullable=False))
    access_mode: str = Field(sa_column=Column(Text, nullable=False))
    schedule: Optional[dict[str, Any]] = Field(
        default=None,
        sa_column=Column(JSONB, nullable=True),
    )
    is_active: bool = Field(
        default=True,
        sa_column=Column(Boolean, nullable=False, server_default=text("true")),
    )
    rule_metadata: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(
            "metadata",
            JSONB,
            nullable=False,
            server_default=text("'{}'::jsonb"),
        ),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )

    team: Optional[Team] = Relationship(back_populates="visibility_rules")


class TeamInvite(SQLModel, table=True):
    """Invitación a un team por QR, link, email o teléfono."""

    __tablename__ = "invites"
    __table_args__ = (
        Index("idx_team_invites_team", "team_id"),
        Index("idx_team_invites_token_hash", "token_hash"),
        Index("idx_team_invites_active", "team_id", "is_active"),
        {"schema": "team"},
    )

    id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        )
    )
    team_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("team.teams.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    created_by_user_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    invite_method: str = Field(sa_column=Column(Text, nullable=False))
    invited_role: str = Field(sa_column=Column(Text, nullable=False))
    token_hash: str = Field(sa_column=Column(Text, nullable=False))
    expires_at: datetime = Field(
        sa_column=Column(TIMESTAMP(timezone=True), nullable=False)
    )
    # Vigencia de la membresía que concede la invitación (NEXUS-S2-02).
    # Independiente de `expires_at`, que es la vigencia del token: un link que
    # caduca mañana puede dar una membresía de un mes. NULL = sin caducidad.
    membership_expires_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(TIMESTAMP(timezone=True), nullable=True),
    )
    max_uses: int = Field(
        default=1,
        sa_column=Column(Integer, nullable=False, server_default=text("1")),
    )
    used_count: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default=text("0")),
    )
    is_active: bool = Field(
        default=True,
        sa_column=Column(Boolean, nullable=False, server_default=text("true")),
    )
    invite_metadata: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(
            "metadata",
            JSONB,
            nullable=False,
            server_default=text("'{}'::jsonb"),
        ),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )

    team: Optional[Team] = Relationship(back_populates="invites")


class TeamShare(SQLModel, table=True):
    """Qué comparte un miembro con un team (NEXUS-S2-02).

    - `source_type='vehicle'` exige `unit_id`; `'none'` lo prohíbe (el miembro
      declara explícitamente que no comparte ninguna fuente).
    - `expires_at` es la vigencia del compartir, independiente de la de la
      membresía: la efectiva es la menor de las dos.
    - `status`: `active` → `paused` ↔ `active`; `revoked` es terminal.

    Gemelo de la migración 048: las restricciones se declaran aquí también
    para que el harness de tests (que construye desde la metadata) las tenga.
    """

    __tablename__ = "team_shares"
    __table_args__ = (
        CheckConstraint(
            "source_type IN ('vehicle', 'none')", name="ck_team_shares_source_type"
        ),
        CheckConstraint(
            "status IN ('active', 'paused', 'revoked')", name="ck_team_shares_status"
        ),
        CheckConstraint(
            "(source_type = 'vehicle' AND unit_id IS NOT NULL)"
            " OR (source_type = 'none' AND unit_id IS NULL)",
            name="ck_team_shares_unit_matches_source",
        ),
        Index("idx_team_shares_team", "team_id"),
        Index("idx_team_shares_member", "member_id"),
        Index("idx_team_shares_unit", "unit_id"),
        # Un miembro no comparte dos veces la misma unidad en el mismo team
        # mientras el compartir siga vivo (los revocados quedan de historial).
        Index(
            "uq_team_shares_live_unit",
            "team_id",
            "member_id",
            "unit_id",
            unique=True,
            postgresql_where=text("status <> 'revoked' AND unit_id IS NOT NULL"),
        ),
        {"schema": "team"},
    )

    id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        )
    )
    team_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("team.teams.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    member_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("team.members.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    source_type: str = Field(sa_column=Column(Text, nullable=False))
    unit_id: Optional[UUID] = Field(
        default=None,
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("units.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    expires_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(TIMESTAMP(timezone=True), nullable=True),
    )
    status: str = Field(
        default="active",
        sa_column=Column(Text, nullable=False, server_default=text("'active'")),
    )
    created_by_user_id: Optional[UUID] = Field(
        default=None,
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )

    team: Optional[Team] = Relationship(back_populates="shares")
    member: Optional[TeamMember] = Relationship(back_populates="shares")


class EmergencyEvent(SQLModel, table=True):
    """Evento de emergencia activado por un usuario dentro de un team."""

    __tablename__ = "emergency_events"
    __table_args__ = (
        Index("idx_emergency_events_team_status", "team_id", "status"),
        {"schema": "team"},
    )

    id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        )
    )
    team_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("team.teams.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    triggered_by_user_id: UUID = Field(
        sa_column=Column(
            PGUUID(as_uuid=True),
            ForeignKey("users.id"),
            nullable=False,
        )
    )
    emergency_type: str = Field(sa_column=Column(Text, nullable=False))
    status: str = Field(
        default="ACTIVE",
        sa_column=Column(Text, nullable=False, server_default=text("'ACTIVE'")),
    )
    started_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            TIMESTAMP(timezone=True),
            nullable=False,
            server_default=text("now()"),
        ),
    )
    ended_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(TIMESTAMP(timezone=True), nullable=True),
    )
    event_metadata: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(
            "metadata",
            JSONB,
            nullable=False,
            server_default=text("'{}'::jsonb"),
        ),
    )
