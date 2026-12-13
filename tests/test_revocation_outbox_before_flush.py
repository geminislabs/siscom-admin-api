"""Filas de `revocation_outbox` insertadas en `before_flush` — NEXUS-S3-05f T3.

Un share de Teams que estrecha (paused/revoked/shortened) deja, dentro de la
misma transacción, una fila por viewer; el rollback se las lleva. Nada se
escribe en Valkey dentro del flush (inv-3f617d0b).
"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.revocation_outbox import RevocationOutbox
from app.services import session_revocation
from app.services.session_revocation import (
    _OUTBOX_IDS,
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
)
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena
NOW = _viewers.NOW


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def share(db_session, escena):
    s = escena["share"]
    db_session.refresh(s)
    for clave in (_SHARES_REVOCAR, _SHARES_REESCRIBIR, _OUTBOX_IDS):
        db_session.info.pop(clave, None)
    return s


def _filas(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _viewers_esperados(escena):
    # Todos los miembros del team menos quien comparte, vencidos incluidos.
    return {escena["viewer"].id, escena["vencido"].id}


@pytest.mark.parametrize("estado", ["paused", "revoked"])
def test_pausar_o_revocar_inserta_una_fila_por_viewer(
    db_session, escena, share, estado
):
    share.status = estado
    db_session.flush()

    filas = _filas(db_session)
    assert {f.viewer_user_id for f in filas} == _viewers_esperados(escena)
    assert {f.reason for f in filas} == {estado}
    assert all(f.scope_ref is None for f in filas)
    assert all(f.attempts == 0 and f.last_error is None for f in filas)
    assert set(db_session.info[_OUTBOX_IDS]) == {f.id for f in filas}


def test_acortar_inserta_shortened(db_session, escena, share):
    share.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    filas = _filas(db_session)
    assert {f.viewer_user_id for f in filas} == _viewers_esperados(escena)
    assert {f.reason for f in filas} == {"shortened"}


def test_nunca_entra_nadie_de_otra_marca_ni_quien_comparte(db_session, escena, share):
    share.status = "revoked"
    db_session.flush()

    viewers = {f.viewer_user_id for f in _filas(db_session)}
    assert escena["ajeno"].id not in viewers
    assert escena["sharer"].id not in viewers


@pytest.mark.parametrize(
    "cambio",
    [
        lambda s: setattr(s, "expires_at", NOW + timedelta(days=30)),  # alargar
        lambda s: setattr(s, "expires_at", None),  # quitar la fecha
    ],
)
def test_ensanchar_no_inserta(db_session, share, cambio):
    cambio(share)
    db_session.flush()

    assert _filas(db_session) == []
    assert _OUTBOX_IDS not in db_session.info


def test_un_segundo_flush_sin_cambios_no_duplica(db_session, escena, share):
    share.status = "paused"
    db_session.flush()
    db_session.flush()

    assert len(_filas(db_session)) == len(_viewers_esperados(escena))


def test_sin_viewers_no_inserta(db_session, escena):
    from uuid import uuid4

    from app.models.team import Team, TeamShare

    # Un team con solo quien comparte: nadie recibe nada.

    team = Team(
        id=uuid4(),
        account_id=escena["team"].account_id,
        name="Solo",
        type="family",
        status="ACTIVE",
    )
    db_session.add(team)
    db_session.flush()
    m = _viewers._member(db_session, team.id, escena["sharer"].id, role="OWNER")
    solo = TeamShare(
        id=uuid4(),
        team_id=team.id,
        member_id=m.id,
        source_type="none",
        status="active",
    )
    db_session.add(solo)
    db_session.commit()
    db_session.refresh(solo)
    db_session.info.pop(_OUTBOX_IDS, None)

    solo.status = "revoked"
    db_session.flush()

    assert _filas(db_session) == []


def test_la_fila_esta_en_la_transaccion_y_el_rollback_se_la_lleva(
    db_session, escena, share
):
    share.status = "paused"
    db_session.flush()
    # La ve la conexión de la propia transacción, antes de cualquier commit.
    assert len(_filas(db_session)) == len(_viewers_esperados(escena))

    db_session.rollback()

    assert _filas(db_session) == []
    assert _OUTBOX_IDS not in db_session.info


def test_nada_se_escribe_en_valkey_al_encolar(db_session, share):
    llamadas = []

    class Espia:
        def __getattr__(self, nombre):
            llamadas.append(nombre)
            return lambda *a, **k: None

    session_revocation.usar_store(lambda: Espia())
    try:
        share.status = "revoked"
        db_session.flush()
    finally:
        session_revocation.usar_store(None)

    assert llamadas == []
    assert _filas(db_session)


def test_el_commit_no_arrastra_ids_a_la_siguiente_transaccion(db_session, share):
    share.status = "paused"
    db_session.flush()
    assert db_session.info.get(_OUTBOX_IDS)

    db_session.commit()

    assert _OUTBOX_IDS not in db_session.info
