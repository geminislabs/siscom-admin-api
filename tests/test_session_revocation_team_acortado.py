"""Acortar el reloj de un team revoca sus shares activos — NEXUS-S3-05b2 T6.

`team.teams.expires_at` que se acorta (NULL → fecha, fecha → otra anterior, o
anterior desconocido con fecha nueva) encola en `revocation_outbox`, dentro
de la misma transacción, una fila por viewer de cada share `active` del team
con `reason='team_shortened'`. Alargarlo o ponerlo a NULL no encola nada.
Nada se escribe en Valkey antes del commit (inv-3f617d0b).
"""

from datetime import timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import Team, TeamShare
from app.services import session_revocation
from app.services.session_revocation import (
    _OUTBOX_IDS,
    _OUTBOX_POR_SHARE,
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
)
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena
NOW = _viewers.NOW


class StoreEspia:
    def __init__(self):
        self.revocadas = []
        self.reescritas = []

    def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
        self.revocadas.append((subject_id, mark_revoked))
        return []

    def rewrite_shared_windows(self, subject_id, *, devices, units, purpose=None):
        self.reescritas.append(subject_id)
        return len(devices) + len(units)


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def team(db_session, escena):
    t = escena["team"]
    db_session.refresh(t)
    for clave in (_SHARES_REVOCAR, _SHARES_REESCRIBIR, _OUTBOX_IDS, _OUTBOX_POR_SHARE):
        db_session.info.pop(clave, None)
    return t


def _filas(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _viewers_esperados(escena):
    return {escena["viewer"].id, escena["vencido"].id}


def _poner_vencimiento(db, team, valor):
    team.expires_at = valor
    db.commit()
    db.refresh(team)
    for clave in (_SHARES_REVOCAR, _SHARES_REESCRIBIR, _OUTBOX_IDS, _OUTBOX_POR_SHARE):
        db.info.pop(clave, None)
    db.execute(RevocationOutbox.__table__.delete())


def test_de_null_a_fecha_encola_team_shortened(db_session, escena, team):
    assert team.expires_at is None
    team.expires_at = NOW + timedelta(days=3)
    db_session.flush()

    filas = _filas(db_session)
    assert {f.viewer_user_id for f in filas} == _viewers_esperados(escena)
    assert {f.reason for f in filas} == {"team_shortened"}
    assert all(f.scope_ref is None for f in filas)
    assert (team.id, escena["m_sharer"].id, "team_shortened") in db_session.info[
        _SHARES_REVOCAR
    ]


def test_acortar_una_fecha_encola(db_session, escena, team):
    _poner_vencimiento(db_session, team, NOW + timedelta(days=30))

    team.expires_at = NOW + timedelta(days=2)
    db_session.flush()

    filas = _filas(db_session)
    assert {f.viewer_user_id for f in filas} == _viewers_esperados(escena)
    assert {f.reason for f in filas} == {"team_shortened"}


def test_aware_contra_naive_no_rompe_el_flush(db_session, escena, team):
    _poner_vencimiento(db_session, team, NOW + timedelta(days=30))

    team.expires_at = (NOW + timedelta(days=1)).replace(tzinfo=timezone.utc)
    db_session.flush()

    assert {f.reason for f in _filas(db_session)} == {"team_shortened"}


def test_anterior_desconocido_cuenta_como_acortar(db_session, escena, team):
    _poner_vencimiento(db_session, team, NOW + timedelta(days=1))
    db_session.expire(team, ["expires_at"])

    # Alargar, pero sin saber el anterior: se revoca de más, nunca de menos.
    team.expires_at = NOW + timedelta(days=60)
    db_session.flush()

    assert {f.viewer_user_id for f in _filas(db_session)} == _viewers_esperados(escena)


@pytest.mark.parametrize("nuevo", [timedelta(days=60), None])
def test_alargar_o_quitar_la_fecha_no_encola(db_session, escena, team, nuevo):
    _poner_vencimiento(db_session, team, NOW + timedelta(days=5))

    team.expires_at = NOW + nuevo if nuevo is not None else None
    db_session.flush()

    assert _filas(db_session) == []
    assert not db_session.info.get(_SHARES_REVOCAR)
    assert (team.id, escena["m_sharer"].id) in db_session.info[_SHARES_REESCRIBIR]


def test_otro_cambio_del_team_no_encola(db_session, team):
    team.name = "Renombrado"
    db_session.flush()

    assert _filas(db_session) == []


def test_solo_shares_activos_del_team(db_session, escena, team):
    share = escena["share"]
    db_session.refresh(share)
    share.status = "revoked"
    db_session.commit()
    db_session.refresh(team)
    db_session.execute(RevocationOutbox.__table__.delete())
    db_session.info.pop(_SHARES_REVOCAR, None)

    team.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    assert _filas(db_session) == []


def test_nunca_entra_otra_marca_ni_quien_comparte(db_session, escena, team):
    # Un share activo en el team de otra marca no debe colarse.
    db_session.add(
        TeamShare(
            id=uuid4(),
            team_id=escena["team_ajeno"].id,
            member_id=escena["m_ajeno"].id,
            source_type="none",
            status="active",
        )
    )
    db_session.commit()
    db_session.refresh(team)

    team.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    viewers = {f.viewer_user_id for f in _filas(db_session)}
    assert escena["ajeno"].id not in viewers
    assert escena["sharer"].id not in viewers


def test_rollback_se_lleva_las_filas(db_session, escena, team):
    team.expires_at = NOW + timedelta(days=1)
    db_session.flush()
    assert _filas(db_session)

    db_session.rollback()

    assert _filas(db_session) == []


def test_nada_en_valkey_antes_del_commit_y_after_commit_vacia(db_session, escena, team):
    espia = StoreEspia()
    session_revocation.usar_store(lambda: espia)
    try:
        team.expires_at = NOW + timedelta(days=1)
        db_session.flush()
        assert espia.revocadas == []

        db_session.commit()
    finally:
        session_revocation.usar_store(None)

    assert {v for v, _ in espia.revocadas} == _viewers_esperados(escena)
    assert {m for _, m in espia.revocadas} == {"team_shortened"}
    assert _filas(db_session) == []


def test_team_nuevo_no_encola(db_session, escena):
    nuevo = Team(
        id=uuid4(),
        account_id=escena["team"].account_id,
        name="Nuevo",
        type="family",
        status="ACTIVE",
        expires_at=NOW + timedelta(days=1),
    )
    db_session.add(nuevo)
    db_session.flush()

    assert _filas(db_session) == []
