"""
Schemas para Teams, Members y Visibility Rules.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.utils.datetime import as_naive_utc, utcnow


class TeamType(str, Enum):
    """Tipos de team válidos."""

    FAMILY = "FAMILY"
    WORKFORCE = "WORKFORCE"
    FRIENDS = "FRIENDS"
    EMERGENCY = "EMERGENCY"
    TEMPORARY = "TEMPORARY"
    TRAVEL = "TRAVEL"
    EVENT = "EVENT"


class TeamStatus(str, Enum):
    """Estados de team válidos."""

    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    EXPIRED = "EXPIRED"
    DELETED = "DELETED"


class TeamRole(str, Enum):
    """Roles de miembro válidos."""

    OWNER = "OWNER"
    ADMIN = "ADMIN"
    MEMBER = "MEMBER"
    DEPENDENT = "DEPENDENT"
    EMPLOYEE = "EMPLOYEE"
    VIEWER = "VIEWER"
    EMERGENCY_CONTACT = "EMERGENCY_CONTACT"
    GUEST = "GUEST"


class AccessMode(str, Enum):
    """Modos de acceso para reglas de visibilidad."""

    ALWAYS = "ALWAYS"
    SCHEDULED = "SCHEDULED"
    ON_DEMAND = "ON_DEMAND"
    EMERGENCY_ONLY = "EMERGENCY_ONLY"


class TeamCreate(BaseModel):
    """Schema para crear un team."""

    name: str = Field(..., min_length=1, max_length=120)
    type: TeamType
    timezone: str = Field(default="UTC")
    expires_at: Optional[datetime] = None
    auto_delete_at: Optional[datetime] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("expires_at")
    @classmethod
    def expires_at_must_be_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        if v is not None and v <= utcnow():
            raise ValueError("expires_at debe ser una fecha futura")
        return v

    @field_validator("auto_delete_at")
    @classmethod
    def auto_delete_at_must_be_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        if v is not None and v <= utcnow():
            raise ValueError("auto_delete_at debe ser una fecha futura")
        return v


class TeamUpdate(BaseModel):
    """Schema para actualizar un team."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    timezone: Optional[str] = None
    expires_at: Optional[datetime] = None
    auto_delete_at: Optional[datetime] = None
    metadata: Optional[dict[str, Any]] = None


class TeamOut(BaseModel):
    """Schema de salida para un team."""

    id: UUID
    account_id: UUID
    name: str
    type: TeamType
    status: TeamStatus
    timezone: str
    expires_at: Optional[datetime] = None
    auto_delete_at: Optional[datetime] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_by_user_id: Optional[UUID] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class TeamListItem(BaseModel):
    """Schema resumido para listado de teams."""

    id: UUID
    name: str
    type: TeamType
    status: TeamStatus
    timezone: str
    expires_at: Optional[datetime] = None
    my_role: TeamRole
    member_count: int

    class Config:
        from_attributes = True


class TeamStatusOut(BaseModel):
    """Schema para respuestas de cambio de estado."""

    id: UUID
    status: TeamStatus


def _future_naive_utc(v: Optional[datetime], campo: str) -> Optional[datetime]:
    """Normaliza a UTC naive (como `utcnow()`) y exige que sea futura."""
    if v is None:
        return None
    v_naive = as_naive_utc(v)
    if v_naive <= utcnow():
        raise ValueError(f"{campo} debe ser una fecha futura")
    return v_naive


class TeamMemberUpdate(BaseModel):
    """Schema para actualizar un miembro.

    `expires_at` mueve el reloj de la membresía sin tocar la invitación. Para
    quitar la caducidad, enviar `clear_expires_at: true`.
    """

    role: Optional[TeamRole] = None
    metadata: Optional[dict[str, Any]] = None
    expires_at: Optional[datetime] = None
    clear_expires_at: bool = False

    @field_validator("expires_at")
    @classmethod
    def expires_at_must_be_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _future_naive_utc(v, "expires_at")

    @model_validator(mode="after")
    def no_set_and_clear(self) -> "TeamMemberUpdate":
        if self.expires_at is not None and self.clear_expires_at:
            raise ValueError("expires_at y clear_expires_at son excluyentes")
        return self


class TeamMemberOut(BaseModel):
    """Schema de salida para un miembro."""

    id: UUID
    team_id: UUID
    user_id: UUID
    display_name: Optional[str] = None
    role: TeamRole
    joined_at: datetime
    expires_at: Optional[datetime] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    class Config:
        from_attributes = True


class MyPermissionsOut(BaseModel):
    """Schema para permisos del usuario actual en un team."""

    team_id: UUID
    user_id: UUID
    role: TeamRole
    permissions: dict[str, bool]


class ScheduleWindow(BaseModel):
    """Ventana de horario para reglas de visibilidad."""

    days: list[str] = Field(..., description="Días: MON, TUE, WED, THU, FRI, SAT, SUN")
    start: str = Field(..., pattern=r"^\d{2}:\d{2}$", description="Hora inicio HH:mm")
    end: str = Field(..., pattern=r"^\d{2}:\d{2}$", description="Hora fin HH:mm")


class VisibilitySchedule(BaseModel):
    """Estructura de schedule para reglas SCHEDULED."""

    timezone: str = Field(default="UTC")
    windows: list[ScheduleWindow]


class VisibilityRuleCreate(BaseModel):
    """Schema para crear una regla de visibilidad."""

    subject_role: TeamRole
    viewer_role: TeamRole
    access_mode: AccessMode
    schedule: Optional[VisibilitySchedule] = None
    is_active: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def schedule_required_for_scheduled(self) -> "VisibilityRuleCreate":
        if self.access_mode == AccessMode.SCHEDULED and self.schedule is None:
            raise ValueError("schedule es requerido cuando access_mode es SCHEDULED")
        return self


class VisibilityRuleUpdate(BaseModel):
    """Schema para actualizar una regla de visibilidad."""

    subject_role: Optional[TeamRole] = None
    viewer_role: Optional[TeamRole] = None
    access_mode: Optional[AccessMode] = None
    schedule: Optional[VisibilitySchedule] = None
    is_active: Optional[bool] = None
    metadata: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def schedule_required_for_scheduled(self) -> "VisibilityRuleUpdate":
        if self.access_mode == AccessMode.SCHEDULED and self.schedule is None:
            raise ValueError("schedule es requerido cuando access_mode es SCHEDULED")
        return self


class VisibilityRuleStatusOut(BaseModel):
    """Schema para respuestas de activar/desactivar regla."""

    id: UUID
    is_active: bool


class VisibilityRuleOut(BaseModel):
    """Schema de salida para una regla de visibilidad."""

    id: UUID
    team_id: UUID
    subject_role: TeamRole
    viewer_role: TeamRole
    access_mode: AccessMode
    schedule: Optional[dict[str, Any]] = None
    is_active: bool
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class TeamActivateRequest(BaseModel):
    """Request opcional para reactivar un team."""

    expires_at: Optional[datetime] = None


class InviteMethod(str, Enum):
    """Métodos de invitación válidos."""

    QR = "QR"
    LINK = "LINK"
    EMAIL = "EMAIL"
    PHONE = "PHONE"


class TeamInviteCreate(BaseModel):
    """Schema para crear una invitación."""

    invite_method: InviteMethod
    invited_role: TeamRole = Field(default=TeamRole.MEMBER)
    expires_at: datetime
    # Vigencia de la membresía concedida; independiente de `expires_at` (la
    # del token). NULL = membresía sin caducidad.
    membership_expires_at: Optional[datetime] = None
    max_uses: int = Field(default=1, ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("membership_expires_at")
    @classmethod
    def membership_expires_at_must_be_future(
        cls, v: Optional[datetime]
    ) -> Optional[datetime]:
        return _future_naive_utc(v, "membership_expires_at")

    @field_validator("expires_at")
    @classmethod
    def expires_at_must_be_future(cls, v: datetime) -> datetime:
        # Si el datetime tiene timezone, convertirlo a naive UTC para comparar
        v_naive = v.replace(tzinfo=None) if v.tzinfo else v
        if v_naive <= utcnow():
            raise ValueError("expires_at debe ser una fecha futura")
        # Retornar naive UTC (consistente con el resto del proyecto)
        return v_naive


class TeamInviteOut(BaseModel):
    """Schema de salida para una invitación (sin token)."""

    id: UUID
    team_id: UUID
    invite_method: InviteMethod
    invited_role: TeamRole
    expires_at: datetime
    membership_expires_at: Optional[datetime] = None
    max_uses: int
    used_count: int
    is_active: bool
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    class Config:
        from_attributes = True


class TeamInviteCreatedOut(TeamInviteOut):
    """Schema de salida al crear invitación (incluye token una sola vez)."""

    token: str
    invite_url: str


class TeamInviteRevokeOut(BaseModel):
    """Schema para respuesta de revocar invitación."""

    id: UUID
    is_active: bool


class InvitePublicOut(BaseModel):
    """Información pública mínima de una invitación."""

    team_id: UUID
    team_name: str
    team_type: TeamType
    invited_role: TeamRole
    expires_at: datetime


class InviteAcceptOut(BaseModel):
    """Schema de respuesta al aceptar una invitación."""

    team_id: UUID
    member_id: UUID
    role: TeamRole


# --- Team shares (NEXUS-S2-02) ---


class ShareSourceType(str, Enum):
    VEHICLE = "vehicle"
    NONE = "none"


class ShareStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    REVOKED = "revoked"


class TeamShareCreate(BaseModel):
    """Lo que un miembro comparte con el team."""

    source_type: ShareSourceType
    unit_id: Optional[UUID] = None
    expires_at: Optional[datetime] = None

    @field_validator("expires_at")
    @classmethod
    def expires_at_must_be_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _future_naive_utc(v, "expires_at")

    @model_validator(mode="after")
    def unit_matches_source(self) -> "TeamShareCreate":
        if self.source_type == ShareSourceType.VEHICLE and self.unit_id is None:
            raise ValueError("source_type=vehicle requiere unit_id")
        if self.source_type == ShareSourceType.NONE and self.unit_id is not None:
            raise ValueError("source_type=none no admite unit_id")
        return self


class TeamShareUpdate(BaseModel):
    """Cambia estado o vigencia de un compartir. La fuente no se edita:
    para compartir otra unidad se revoca y se crea uno nuevo."""

    status: Optional[ShareStatus] = None
    expires_at: Optional[datetime] = None
    clear_expires_at: bool = False

    @field_validator("expires_at")
    @classmethod
    def expires_at_must_be_future(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _future_naive_utc(v, "expires_at")

    @model_validator(mode="after")
    def no_set_and_clear(self) -> "TeamShareUpdate":
        if self.expires_at is not None and self.clear_expires_at:
            raise ValueError("expires_at y clear_expires_at son excluyentes")
        return self


class TeamShareOut(BaseModel):
    """Un compartir, con su vigencia efectiva.

    `effective_expires_at` es la menor entre la vigencia del team, la de la
    membresía y la del compartir (reloj de tres niveles); `remaining_seconds`
    es lo que le queda (`None` sin límite, `0` si ya venció) e `is_effective`
    dice si hoy el team recibe esta fuente.

    Referencias de la unidad compartida (NEXUS-S3-BLK-01, DEC-5EEBDF):
    `unit_ref`, `device_ref`, `unit_name` y `plate` son opcionales y `None`
    por defecto. Se calculan para el usuario que hace la petición y solo se
    llenan si se cumplen TODAS:

    - `source_type` es `vehicle` e `is_effective` es `True`;
    - la unidad está en el alcance del usuario calculado con la MISMA función
      que alimenta su data token (`accessible_refs` de
      `app/services/access_control.py`); `device_ref` además debe estar entre
      los devices de ese alcance (si no, va `None` aunque los otros tres se
      llenen).

    Invariante: lo que devuelve la respuesta ⊆ lo que concede el data token del
    mismo usuario en el mismo instante. Shares pausados, revocados o vencidos
    se listan igual, con los cuatro campos en `None`. `device_ref` es el del
    dispositivo asignado hoy a la unidad (`unit_devices.unassigned_at IS
    NULL`, el más reciente). Nunca se expone el `device_id` (IMEI), ni
    `organization_id` ni `account_id`.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "id": "a1b2c3d4-e89b-12d3-a456-426614174000",
                "team_id": "b2c3d4e5-e89b-12d3-a456-426614174000",
                "member_id": "c3d4e5f6-e89b-12d3-a456-426614174000",
                "user_id": "d4e5f6a7-e89b-12d3-a456-426614174000",
                "source_type": "vehicle",
                "unit_id": "def45678-e89b-12d3-a456-426614174000",
                "status": "active",
                "expires_at": None,
                "membership_expires_at": None,
                "effective_expires_at": None,
                "remaining_seconds": None,
                "is_effective": True,
                "created_at": "2026-12-01T12:00:00",
                "updated_at": "2026-12-01T12:00:00",
                "unit_ref": "e5f6a7b8-e89b-12d3-a456-426614174000",
                "device_ref": "f6a7b8c9-e89b-12d3-a456-426614174000",
                "unit_name": "Camión 01",
                "plate": "ABC-123-D",
            }
        }
    )

    id: UUID
    team_id: UUID
    member_id: UUID
    user_id: UUID
    source_type: ShareSourceType
    unit_id: Optional[UUID] = None
    status: ShareStatus
    expires_at: Optional[datetime] = None
    membership_expires_at: Optional[datetime] = None
    effective_expires_at: Optional[datetime] = None
    remaining_seconds: Optional[int] = None
    is_effective: bool
    created_at: datetime
    updated_at: datetime
    unit_ref: Optional[UUID] = None
    device_ref: Optional[UUID] = None
    unit_name: Optional[str] = None
    plate: Optional[str] = None


class ShareableUnitOut(BaseModel):
    """Una unidad que el usuario puede compartir hoy en el team
    (NEXUS-S3-05e, `GET /teams/{id}/shareable-units`).

    No expone `organization_id` ni ningún otro id de organización o cuenta.
    `plate` es `None` si la unidad no tiene `vehicle_profile` o placa.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "unit_id": "def45678-e89b-12d3-a456-426614174000",
                "name": "Camión 01",
                "plate": "ABC-123-D",
            }
        }
    )

    unit_id: UUID
    name: str
    plate: Optional[str] = None
