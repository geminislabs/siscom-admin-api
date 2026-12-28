"""La migración 050 crea `revocation_outbox` y su downgrade la quita entera."""

import uuid

import pytest
from sqlalchemy import create_engine, text

from tests import esquema_desechable as desechable

BASE = "siscom_test_revocation_outbox"


@pytest.fixture(scope="module")
def engine():
    desechable.preparar(BASE, informar=False)
    eng = create_engine(desechable.url(BASE))
    yield eng
    eng.dispose()


def _columnas(c) -> dict[str, tuple[str, str, str | None]]:
    filas = c.execute(text("""
            SELECT column_name, data_type, is_nullable, column_default
              FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'revocation_outbox'
            """)).all()
    return {f[0]: (f[1], f[2], f[3]) for f in filas}


def _indice_existe(c) -> bool:
    return bool(c.execute(text("""
                SELECT 1 FROM pg_indexes
                 WHERE schemaname = 'public'
                   AND indexname = 'ix_revocation_outbox_viewer_user_id'
                """)).scalar())


def test_crea_la_tabla_con_sus_columnas_e_indice(engine):
    with engine.connect() as c:
        cols = _columnas(c)
        assert _indice_existe(c)
    assert set(cols) == {
        "id",
        "scope_ref",
        "viewer_user_id",
        "reason",
        "created_at",
        "attempts",
        "last_error",
    }
    assert cols["id"][:2] == ("uuid", "NO")
    assert "gen_random_uuid" in cols["id"][2]
    assert cols["scope_ref"][:2] == ("uuid", "YES")
    assert cols["viewer_user_id"][:2] == ("uuid", "NO")
    assert cols["reason"][:2] == ("text", "NO")
    assert cols["created_at"][:2] == ("timestamp without time zone", "NO")
    assert cols["attempts"][:2] == ("integer", "NO")
    assert cols["attempts"][2] == "0"
    assert cols["last_error"][:2] == ("text", "YES")


def test_sin_fk_a_users_y_con_defaults(engine):
    """Una fila pendiente no impide borrar a un usuario: no hay FK."""
    with engine.connect() as c:
        fks = c.execute(text("""
                SELECT count(*) FROM information_schema.table_constraints
                 WHERE table_schema = 'public'
                   AND table_name = 'revocation_outbox'
                   AND constraint_type = 'FOREIGN KEY'
                """)).scalar()
        assert fks == 0

    with engine.connect() as c:
        tx = c.begin()
        try:
            # Un viewer que no existe en users: se acepta.
            fila = c.execute(
                text(
                    "INSERT INTO public.revocation_outbox (viewer_user_id, reason) "
                    "VALUES (:v, 'revoked') "
                    "RETURNING id, scope_ref, attempts, last_error, created_at"
                ),
                {"v": uuid.uuid4()},
            ).one()
            assert fila.id is not None
            assert fila.scope_ref is None
            assert fila.attempts == 0
            assert fila.last_error is None
            assert fila.created_at is not None
        finally:
            tx.rollback()


def test_downgrade_quita_tabla_e_indice_y_upgrade_la_repone(engine):
    assert desechable.alembic(BASE, "downgrade", "048_team_shares_y_vigencias") == 0
    with engine.connect() as c:
        assert _columnas(c) == {}
        assert not _indice_existe(c)

    assert desechable.alembic(BASE, "upgrade", "head") == 0
    with engine.connect() as c:
        assert "viewer_user_id" in _columnas(c)
        assert _indice_existe(c)


# --- El modelo (`create_all()` de la base de tests) coincide con la 050 ---


def test_el_modelo_crea_la_misma_tabla_en_la_base_de_tests(db_session):
    """El harness construye la base con `create_all()`: el modelo debe dar las
    mismas columnas, nulabilidad, defaults e índice que la migración 050."""
    c = db_session.connection()
    cols = _columnas(c)
    assert _indice_existe(c)
    assert set(cols) == {
        "id",
        "scope_ref",
        "viewer_user_id",
        "reason",
        "created_at",
        "attempts",
        "last_error",
    }
    assert cols["id"][:2] == ("uuid", "NO")
    assert "gen_random_uuid" in cols["id"][2]
    assert cols["scope_ref"][:2] == ("uuid", "YES")
    assert cols["viewer_user_id"][:2] == ("uuid", "NO")
    assert cols["reason"][:2] == ("text", "NO")
    assert cols["created_at"][:2] == ("timestamp without time zone", "NO")
    assert "now()" in cols["created_at"][2]
    assert cols["attempts"][:2] == ("integer", "NO")
    assert cols["attempts"][2] == "0"
    assert cols["last_error"][:2] == ("text", "YES")

    checks = c.execute(text("""
            SELECT count(*) FROM information_schema.table_constraints
             WHERE table_schema = 'public'
               AND table_name = 'revocation_outbox'
               AND constraint_type IN ('CHECK', 'FOREIGN KEY')
               AND constraint_name NOT LIKE '%_not_null'
            """)).scalar()
    assert checks == 0, "reason no lleva CHECK ni hay FK a users (050)"


def test_el_modelo_inserta_con_los_defaults(db_session):
    from app.models import RevocationOutbox

    fila = RevocationOutbox(viewer_user_id=uuid.uuid4(), reason="revoked")
    # El id se conoce antes del flush: before_flush lo apunta en session.info.
    assert fila.id is not None
    db_session.add(fila)
    db_session.flush()
    db_session.refresh(fila)
    assert fila.scope_ref is None
    assert fila.attempts == 0
    assert fila.last_error is None
    assert fila.created_at is not None
