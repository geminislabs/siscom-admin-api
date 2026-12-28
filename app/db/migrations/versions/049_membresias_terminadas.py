"""Las membresías se terminan, no se borran: team.members.ended_at/ended_reason

Revision ID: 049_membresias_terminadas
Revises: 050_revocation_outbox
Create Date: 2026-12-13 00:00:00.000000

POR QUE
=======
NEXUS-S3-05b1. El titular de los datos tiene derecho (ARCO) a saber quién pudo
ver su ubicación. Hasta hoy quitar a un miembro hacía `DELETE` de su fila en
`team.members` y, por `ON DELETE CASCADE`, de sus `team_shares`: el historial
desaparecía. Y borrar una unidad se llevaba en cascada los shares que la
compartían.

QUE HACE (en este orden)
========================
1. Añade `ended_at` (TIMESTAMP sin zona, UTC naive) y `ended_reason` (TEXT) a
   `team.members`, con dos CHECK:
   - `ck_team_members_ended_reason`: solo `removed`, `left`,
     `membership_expired`, `team_purged` y `user_removed`
     (`MembershipEndReason` en `app/models/team.py`).
   - `ck_team_members_ended_coherencia`: las dos columnas van juntas, o las dos
     NULL o las dos con valor.
2. Crea el índice único parcial `uq_team_members_active (team_id, user_id)
   WHERE ended_at IS NULL`: solo puede haber una membresía *no terminada* por
   persona y team. Las terminadas quedan como historial y una reinvitación crea
   una fila nueva.
3. Borra `uq_team_member` (UNIQUE (team_id, user_id) de la 016), que impedía
   ese historial.
4. Recrea `fk_team_shares_unit` con `ON DELETE RESTRICT`: borrar físicamente
   una unidad con shares falla; las unidades se dan de baja con `deleted_at`.

Columnas nuevas NULL y sin default: `ADD COLUMN` no reescribe la tabla. Las
filas existentes quedan todas vigentes (`ended_at IS NULL`), así que el índice
parcial se construye sin conflictos: `uq_team_member` ya garantizaba la
unicidad del par.

IMPORTANTE: el historial ya borrado no se recupera. Las membresías y los shares
que se borraron antes de esta migración (con `DELETE` o en cascada) no vuelven;
el historial empieza a guardarse a partir de aquí.

ORDEN DE APLICACION
===================
Decisión del Architect (opción A): esta migración conserva el número 049 pero
cuelga de la 050, que ya estaba aplicada en las bases de desarrollo. El orden
real de aplicación es **048 → 050 → 049**. No se edita la 050 ni hay que
reiniciar bases. `tests/test_migrations_chain.py` registra esta única excepción
a la regla de que el prefijo crece con la cadena.

ROLLBACK
========
`downgrade` revierte en orden inverso: FK de vuelta a `CASCADE`, recrea
`uq_team_member`, borra el índice parcial, los CHECK y las columnas.

Antes de tocar nada aborta con `RuntimeError` si hay alguna membresía
terminada (`ended_at IS NOT NULL`): al quitar la columna esos ex-miembros
volverían a quedar vigentes y recuperarían el acceso. El mensaje da el conteo y
los pares `(team_id, user_id)` duplicados, que además impedirían recrear
`uq_team_member`. **Nunca borra filas**: decidir qué hacer con ese historial es
una decisión humana (ARCO), no de la migración.
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "049_membresias_terminadas"
down_revision: Union[str, None] = "050_revocation_outbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Cerrada: la replica `MembershipEndReason` en el modelo. No se importa de ahí
# para que la migración no cambie si el modelo cambia.
MOTIVOS = ("removed", "left", "membership_expired", "team_purged", "user_removed")
_MOTIVOS_SQL = ", ".join(f"'{m}'" for m in MOTIVOS)


def sentencias() -> list[str]:
    return [
        # 1. Columnas y CHECK.
        "ALTER TABLE team.members "
        "ADD COLUMN IF NOT EXISTS ended_at timestamp without time zone NULL",
        "ALTER TABLE team.members ADD COLUMN IF NOT EXISTS ended_reason text NULL",
        "ALTER TABLE team.members "
        "DROP CONSTRAINT IF EXISTS ck_team_members_ended_reason",
        "ALTER TABLE team.members ADD CONSTRAINT ck_team_members_ended_reason "
        f"CHECK (ended_reason IS NULL OR ended_reason IN ({_MOTIVOS_SQL}))",
        "ALTER TABLE team.members "
        "DROP CONSTRAINT IF EXISTS ck_team_members_ended_coherencia",
        "ALTER TABLE team.members ADD CONSTRAINT ck_team_members_ended_coherencia "
        "CHECK ((ended_at IS NULL) = (ended_reason IS NULL))",
        # 2. Unicidad de la membresía no terminada.
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_team_members_active "
        "ON team.members (team_id, user_id) WHERE ended_at IS NULL",
        # 3. La unicidad total impedía guardar historial.
        "ALTER TABLE team.members DROP CONSTRAINT IF EXISTS uq_team_member",
        # 4. Borrar una unidad no se lleva el historial de shares.
        """
        ALTER TABLE team.team_shares
            DROP CONSTRAINT IF EXISTS fk_team_shares_unit,
            ADD CONSTRAINT fk_team_shares_unit FOREIGN KEY (unit_id)
                REFERENCES public.units (id) ON DELETE RESTRICT
        """,
    ]


def sentencias_downgrade() -> list[str]:
    return [
        # 4. FK de vuelta a CASCADE (como la dejó la 048).
        """
        ALTER TABLE team.team_shares
            DROP CONSTRAINT IF EXISTS fk_team_shares_unit,
            ADD CONSTRAINT fk_team_shares_unit FOREIGN KEY (unit_id)
                REFERENCES public.units (id) ON DELETE CASCADE
        """,
        # 3. Unicidad total (como la dejó la 016).
        "ALTER TABLE team.members DROP CONSTRAINT IF EXISTS uq_team_member",
        "ALTER TABLE team.members "
        "ADD CONSTRAINT uq_team_member UNIQUE (team_id, user_id)",
        # 2. Índice parcial.
        "DROP INDEX IF EXISTS team.uq_team_members_active",
        # 1. CHECK y columnas.
        "ALTER TABLE team.members "
        "DROP CONSTRAINT IF EXISTS ck_team_members_ended_coherencia",
        "ALTER TABLE team.members "
        "DROP CONSTRAINT IF EXISTS ck_team_members_ended_reason",
        "ALTER TABLE team.members DROP COLUMN IF EXISTS ended_reason",
        "ALTER TABLE team.members DROP COLUMN IF EXISTS ended_at",
    ]


def comprobar_que_se_puede_revertir(conn) -> None:
    """Aborta si revertir devolvería el acceso a ex-miembros o rompería la
    unicidad. Nunca borra filas."""
    terminadas = conn.execute(
        text("SELECT count(*) FROM team.members WHERE ended_at IS NOT NULL")
    ).scalar()
    duplicados = conn.execute(text("""
            SELECT team_id, user_id
              FROM team.members
             GROUP BY 1, 2
            HAVING count(*) > 1
             ORDER BY 1, 2
            """)).all()
    if not terminadas and not duplicados:
        return

    partes = [
        "No se puede revertir la 049_membresias_terminadas.",
        f"Hay {terminadas} membresía(s) terminada(s) (ended_at IS NOT NULL): al "
        "quitar la columna esos ex-miembros volverían a quedar vigentes.",
    ]
    if duplicados:
        pares = ", ".join(f"({t}, {u})" for t, u in duplicados)
        partes.append(
            f"Hay {len(duplicados)} par(es) (team_id, user_id) duplicado(s) que "
            f"impiden recrear uq_team_member: {pares}."
        )
    partes.append(
        "La migración no borra historial: decide qué hacer con esas filas y "
        "vuelve a intentarlo."
    )
    raise RuntimeError(" ".join(partes))


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for sql in sentencias():
        op.execute(sql)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    comprobar_que_se_puede_revertir(op.get_bind())
    for sql in sentencias_downgrade():
        op.execute(sql)
