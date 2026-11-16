"""Fuentes compartidas en teams y vigencia de membresías: team.team_shares

Revision ID: 048_team_shares_y_vigencias
Revises: 047_politica_de_versiones
Create Date: 2026-11-15 00:00:00.000000

POR QUE
=======
NEXUS-S2-02. Un miembro de un team decide qué comparte con él (hoy, un
vehículo o explícitamente nada), con su propia vigencia y un estado que puede
pausar o revocar. Y la pertenencia misma tiene caducidad, con un reloj
independiente en la invitación y en el miembro:

- `team.invites.membership_expires_at`: cuánto dura la membresía que concede
  la invitación. Distinto de `invites.expires_at`, que es la vigencia del
  token.
- `team.members.expires_at`: la vigencia de *esta* membresía. Se copia de la
  invitación al aceptar y se mueve sin tocarla.

QUE HACE
========
Dos columnas nulas (sin reescritura de tabla, sin backfill: `NULL` = sin
caducidad, que es como funcionan hoy todas las membresías) y una tabla nueva.
Al desplegar no cambia nada para ninguna membresía existente.

ROLLBACK
========
`downgrade` borra la tabla y las dos columnas. Se pierde qué compartía cada
miembro y las caducidades fijadas: anotarlas antes
(`SELECT * FROM team.team_shares`).
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

from app.core.config import settings

# revision identifiers, used by Alembic.
revision: str = "048_team_shares_y_vigencias"
down_revision: Union[str, None] = "047_politica_de_versiones"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def sentencias() -> list[str]:
    return [
        "ALTER TABLE team.members ADD COLUMN IF NOT EXISTS expires_at timestamptz NULL",
        "ALTER TABLE team.invites "
        "ADD COLUMN IF NOT EXISTS membership_expires_at timestamptz NULL",
        """
        CREATE TABLE IF NOT EXISTS team.team_shares (
            id uuid DEFAULT gen_random_uuid() NOT NULL,
            team_id uuid NOT NULL,
            member_id uuid NOT NULL,
            source_type text NOT NULL,
            unit_id uuid NULL,
            expires_at timestamptz NULL,
            status text DEFAULT 'active' NOT NULL,
            created_by_user_id uuid NULL,
            created_at timestamptz DEFAULT now() NOT NULL,
            updated_at timestamptz DEFAULT now() NOT NULL,
            CONSTRAINT team_shares_pkey PRIMARY KEY (id),
            CONSTRAINT fk_team_shares_team FOREIGN KEY (team_id)
                REFERENCES team.teams (id) ON DELETE CASCADE,
            CONSTRAINT fk_team_shares_member FOREIGN KEY (member_id)
                REFERENCES team.members (id) ON DELETE CASCADE,
            CONSTRAINT fk_team_shares_unit FOREIGN KEY (unit_id)
                REFERENCES public.units (id) ON DELETE CASCADE,
            CONSTRAINT fk_team_shares_created_by FOREIGN KEY (created_by_user_id)
                REFERENCES public.users (id) ON DELETE SET NULL,
            CONSTRAINT ck_team_shares_source_type
                CHECK (source_type IN ('vehicle', 'none')),
            CONSTRAINT ck_team_shares_status
                CHECK (status IN ('active', 'paused', 'revoked')),
            CONSTRAINT ck_team_shares_unit_matches_source CHECK (
                (source_type = 'vehicle' AND unit_id IS NOT NULL)
                OR (source_type = 'none' AND unit_id IS NULL)
            )
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_team_shares_team "
        "ON team.team_shares (team_id)",
        "CREATE INDEX IF NOT EXISTS idx_team_shares_member "
        "ON team.team_shares (member_id)",
        "CREATE INDEX IF NOT EXISTS idx_team_shares_unit "
        "ON team.team_shares (unit_id)",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_team_shares_live_unit
            ON team.team_shares (team_id, member_id, unit_id)
            WHERE status <> 'revoked' AND unit_id IS NOT NULL
        """,
    ]


def _conceder_al_runtime() -> None:
    """DML para el runtime: ver `_conceder_al_runtime` en la 046."""
    runtime = settings.DB_USER
    existe = (
        op.get_bind()
        .execute(
            text(
                "SELECT 1 FROM pg_roles WHERE rolname = :r AND rolname <> current_user"
            ),
            {"r": runtime},
        )
        .scalar()
    )
    if existe:
        op.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON team.team_shares "
            f'TO "{runtime}"'
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for sql in sentencias():
        op.execute(sql)
    _conceder_al_runtime()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TABLE IF EXISTS team.team_shares")
    op.execute("ALTER TABLE team.invites DROP COLUMN IF EXISTS membership_expires_at")
    op.execute("ALTER TABLE team.members DROP COLUMN IF EXISTS expires_at")
