"""
Outbox transaccional de revocaciones (migración 050, NEXUS-S3-05f).

Una fila = una revocación ya confirmada en la base que falta escribir en Valkey.
Se inserta en `before_flush`, dentro de la transacción del cambio, y la vacía
`vaciar_pendientes` (`app/services/revocation_outbox.py`).

Espejo de `app/db/migrations/versions/050_revocation_outbox.py`:
- `scope_ref` NULL = revocar todos los alcances SESSION del viewer.
- `reason` es TEXT sin CHECK: los motivos válidos viven en el servicio.
- Sin FK a `users`: una fila pendiente no impide borrar a un usuario.
"""

from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import Column, DateTime, Index, Integer, Text, text
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlmodel import Field, SQLModel


class RevocationOutbox(SQLModel, table=True):
    __tablename__ = "revocation_outbox"
    __table_args__ = (Index("ix_revocation_outbox_viewer_user_id", "viewer_user_id"),)

    # El id se genera en el cliente para conocerlo en before_flush (el
    # after_commit vacía solo las filas de su transacción); la base tiene
    # además su propio DEFAULT, como en la 050.
    id: UUID = Field(
        default_factory=uuid4,
        sa_column=Column(
            PGUUID(as_uuid=True),
            primary_key=True,
            server_default=text("gen_random_uuid()"),
        ),
    )
    scope_ref: Optional[UUID] = Field(
        default=None,
        sa_column=Column(PGUUID(as_uuid=True), nullable=True),
    )
    viewer_user_id: UUID = Field(
        sa_column=Column(PGUUID(as_uuid=True), nullable=False),
    )
    reason: str = Field(sa_column=Column(Text, nullable=False))
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=False),
            nullable=False,
            server_default=text("now()"),
        ),
    )
    attempts: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default=text("0")),
    )
    last_error: Optional[str] = Field(
        default=None,
        sa_column=Column(Text, nullable=True),
    )


class DataTokenScopeRef(SQLModel, table=True):
    """Un data token de sesión emitido (migración 051, NEXUS-S3-05c-b).

    Lo escribe la emisión en Postgres antes de materializar el alcance en
    Valkey; lo lee `vaciar_pendientes` para resolver las filas del outbox con
    `scope_ref` NULL aunque `dt:owner` se haya perdido (Valkey reiniciado).

    Espejo de `app/db/migrations/versions/051_data_token_scope_refs.py`.
    """

    __tablename__ = "data_token_scope_refs"
    __table_args__ = (
        Index("ix_data_token_scope_refs_viewer_user_id", "viewer_user_id"),
    )

    scope_ref: UUID = Field(
        sa_column=Column(PGUUID(as_uuid=True), primary_key=True),
    )
    viewer_user_id: UUID = Field(
        sa_column=Column(PGUUID(as_uuid=True), nullable=False),
    )
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(
            DateTime(timezone=False),
            nullable=False,
            server_default=text("now()"),
        ),
    )
