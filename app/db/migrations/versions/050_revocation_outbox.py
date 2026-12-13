"""Outbox transaccional de revocaciones: public.revocation_outbox

Revision ID: 050_revocation_outbox
Revises: 048_team_shares_y_vigencias
Create Date: 2026-12-13 00:00:00.000000

POR QUE
=======
NEXUS-S3-05f. «Revocar es inmediato» (B14) exige que una revocación confirmada
en la base llegue siempre a Valkey, aunque Valkey falle justo después del
commit. Hoy la escritura en Valkey vive solo en `after_commit`: si falla, la
revocación se pierde y el viewer sigue con su data token hasta que caduque.

QUE HACE
========
Crea la tabla `revocation_outbox`. La fila se inserta en `before_flush`, dentro
de la misma transacción que el cambio del share; la vacía `vaciar_pendientes`
(after_commit, arranque y `POST /auth/data-token`) con
`FOR UPDATE SKIP LOCKED` en su propia conexión.

- `scope_ref` NULL = revocar todos los alcances SESSION del viewer.
- `reason` es TEXT sin CHECK: los motivos válidos se definen en
  `app/services/revocation_outbox.py`, para que historias siguientes añadan
  motivos sin otra migración (decisión del Architect).
- Sin FK a `users`: una fila pendiente no debe impedir borrar a un usuario.

Orden: cuelga de la 048. La 049 no puede colgar de la 050 (el prefijo debe
crecer con la cadena, ver `tests/test_migrations_chain.py`); la migración de
05b1 se numera 051 y cuelga de esta.

Tabla nueva y vacía: sin reescritura ni bloqueo de tablas existentes.

ROLLBACK
========
`downgrade` borra el índice y la tabla. Se pierden las revocaciones aún
pendientes de escribir en Valkey: antes, comprobar que está vacía
(`SELECT count(*) FROM revocation_outbox`) o anotarlas.
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

from app.core.config import settings

# revision identifiers, used by Alembic.
revision: str = "050_revocation_outbox"
down_revision: Union[str, None] = "048_team_shares_y_vigencias"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def sentencias() -> list[str]:
    return [
        """
        CREATE TABLE IF NOT EXISTS public.revocation_outbox (
            id uuid DEFAULT gen_random_uuid() NOT NULL,
            scope_ref uuid NULL,
            viewer_user_id uuid NOT NULL,
            reason text NOT NULL,
            created_at timestamp without time zone DEFAULT now() NOT NULL,
            attempts integer DEFAULT 0 NOT NULL,
            last_error text NULL,
            CONSTRAINT revocation_outbox_pkey PRIMARY KEY (id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_revocation_outbox_viewer_user_id "
        "ON public.revocation_outbox (viewer_user_id)",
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
            "GRANT SELECT, INSERT, UPDATE, DELETE ON public.revocation_outbox "
            f'TO "{runtime}"'
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for sql in sentencias():
        op.execute(sql)
    _conceder_al_runtime()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP INDEX IF EXISTS public.ix_revocation_outbox_viewer_user_id")
    op.execute("DROP TABLE IF EXISTS public.revocation_outbox")
