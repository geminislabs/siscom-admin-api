"""scope_ref emitidos por viewer: public.data_token_scope_refs

Revision ID: 051_data_token_scope_refs
Revises: 049_membresias_terminadas
Create Date: 2026-12-19 00:00:00.000000

POR QUE
=======
NEXUS-S3-05c-b (caso `valkey-caido` del guion E2E). Las filas de
`revocation_outbox` con `scope_ref` NULL (pausar, revocar, terminar membresía…)
se resuelven con el índice inverso `dt:owner` de Valkey. Valkey corre sin
persistencia: si se reinicia con una fila pendiente, el índice está vacío, el
vaciado borra la fila y nunca escribe `dt:scope:<ref>:revoked`. El token viejo
recibe 401 porque sus hashes también se perdieron, pero el plano de datos no
puede distinguir «revocado» de «caducado».

QUE HACE
========
Crea `data_token_scope_refs`: una fila por data token de sesión emitido
(`scope_ref`, dueño, caducidad del alcance). La escribe la emisión en Postgres
—nunca en Valkey— antes de materializar el alcance; la lee `vaciar_pendientes`
(`app/services/revocation_outbox.py`) para las filas con `scope_ref` NULL, y
borra las que ya marcó. La emisión purga además las filas caducadas del mismo
dueño. La única escritura de revocaciones en Valkey sigue siendo el vaciado
(inv-3f617d0b).

- Sin FK a `users`: igual que el outbox, no debe impedir borrar a un usuario.
- `expires_at` con zona: se compara con `now()`.

Tabla nueva y vacía: sin reescritura ni bloqueo de tablas existentes.

ROLLBACK
========
`downgrade` borra el índice y la tabla. Sin ella el vaciado vuelve a depender
solo de `dt:owner` (el hueco de arriba); no se pierde ninguna revocación ya
confirmada.
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

from app.core.config import settings

# revision identifiers, used by Alembic.
revision: str = "051_data_token_scope_refs"
down_revision: Union[str, None] = "049_membresias_terminadas"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def sentencias() -> list[str]:
    return [
        """
        CREATE TABLE IF NOT EXISTS public.data_token_scope_refs (
            scope_ref uuid NOT NULL,
            viewer_user_id uuid NOT NULL,
            expires_at timestamp with time zone NOT NULL,
            created_at timestamp without time zone DEFAULT now() NOT NULL,
            CONSTRAINT data_token_scope_refs_pkey PRIMARY KEY (scope_ref)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_data_token_scope_refs_viewer_user_id "
        "ON public.data_token_scope_refs (viewer_user_id)",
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
            "GRANT SELECT, INSERT, UPDATE, DELETE ON public.data_token_scope_refs "
            f'TO "{runtime}"'
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for sql in sentencias():
        op.execute(sql)
    _conceder_al_runtime()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP INDEX IF EXISTS public.ix_data_token_scope_refs_viewer_user_id")
    op.execute("DROP TABLE IF EXISTS public.data_token_scope_refs")
