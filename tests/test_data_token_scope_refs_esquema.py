"""`data_token_scope_refs`: el modelo y la migración 051 dan la misma tabla.

NEXUS-S3-05c-b. La 051 cuelga de la 049 y es la cabeza; su downgrade quita
tabla e índice y el upgrade los vuelve a crear igual.
"""

import pytest
from sqlalchemy import create_engine, text

from tests import esquema_desechable as desechable


def _columnas(c):
    filas = c.execute(text("""
            SELECT column_name, data_type, is_nullable
              FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'data_token_scope_refs'
            """)).all()
    return {f[0]: (f[1], f[2]) for f in filas}


_ESPERADAS = {
    "scope_ref": ("uuid", "NO"),
    "viewer_user_id": ("uuid", "NO"),
    "expires_at": ("timestamp with time zone", "NO"),
    "created_at": ("timestamp without time zone", "NO"),
}


def _indice_existe(c) -> bool:
    return bool(c.execute(text("""
                SELECT 1 FROM pg_indexes
                 WHERE schemaname = 'public'
                   AND indexname = 'ix_data_token_scope_refs_viewer_user_id'
                """)).scalar())


def test_el_modelo_crea_la_misma_tabla_que_la_051(db_session):
    c = db_session.connection()
    assert _columnas(c) == _ESPERADAS
    assert _indice_existe(c)


BASE = "siscom_test_data_token_scope_refs"


@pytest.fixture(scope="module")
def engine_migrado():
    desechable.preparar(BASE, informar=False)
    eng = create_engine(desechable.url(BASE))
    yield eng
    eng.dispose()


def test_la_051_crea_la_tabla_y_su_downgrade_la_quita(engine_migrado):
    with engine_migrado.connect() as c:
        assert _columnas(c) == _ESPERADAS
        assert _indice_existe(c)

    assert desechable.alembic(BASE, "downgrade", "049_membresias_terminadas") == 0
    with engine_migrado.connect() as c:
        assert _columnas(c) == {}
        assert not _indice_existe(c)

    assert desechable.alembic(BASE, "upgrade", "head") == 0
    with engine_migrado.connect() as c:
        assert _columnas(c) == _ESPERADAS
