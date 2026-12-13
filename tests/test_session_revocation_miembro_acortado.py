"""Acortar la membresía de un team revoca — NEXUS-S3-05b2 T7.

Un `TeamMember` que sigue abierto (`ended_at` NULL antes y después del flush)
cuyo `expires_at` se acorta encola en `revocation_outbox`, dentro de la misma
transacción:

- la fila del propio miembro como viewer (`scope_ref` NULL,
  `reason='membership_shortened'`), por `_encolar_membresias_en_outbox`;
- una fila por viewer de sus shares activos, por la vía de shares
  (`_encolar_en_outbox` con `membership_shortened`).

Alargarlo o quitarle la fecha no encola nada. Si el mismo flush termina la
membresía, gana el fin: una sola fila `membership_ended` y ninguna
`membership_shortened`. Nada se escribe en Valkey antes del commit
(inv-3f617d0b); el `after_commit` vacía todas las filas que insertó el
`before_flush` del mismo commit, cada una con su propio `reason`.
"""

import logging
from datetime import timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.revocation_outbox import RevocationOutbox
from app.models.team import MembershipEndReason, TeamMember
from app.services import session_revocation
from app.services.session_revocation import (
    _OUTBOX_IDS,
    _OUTBOX_MEMBRESIAS,
    _OUTBOX_POR_SHARE,
    _SHARES_REESCRIBIR,
    _SHARES_REVOCAR,
    _USUARIOS,
    REINTENTOS_ESPERAS,
)
from app.utils.datetime import utcnow
from tests import test_session_revocation_viewers as _viewers

escena = _viewers.escena
NOW = _viewers.NOW

_CLAVES = (
    _USUARIOS,
    _SHARES_REVOCAR,
    _SHARES_REESCRIBIR,
    _OUTBOX_IDS,
    _OUTBOX_POR_SHARE,
    _OUTBOX_MEMBRESIAS,
)


class StoreEspia:
    def __init__(self):
        self.revocadas = []

    def revoke_all_for_subject(self, subject_id, purpose, *, mark_revoked=None):
        self.revocadas.append((subject_id, mark_revoked))
        return []

    def rewrite_shared_windows(self, subject_id, *, devices, units, purpose=None):
        return len(devices) + len(units)


@pytest.fixture(autouse=True)
def _registrado():
    session_revocation.registrar()


@pytest.fixture
def sin_esperas(monkeypatch):
    esperas = []
    monkeypatch.setattr(session_revocation, "_dormir", esperas.append)
    return esperas


def _limpiar(db):
    for clave in _CLAVES:
        db.info.pop(clave, None)


def _filas(db):
    return db.execute(select(RevocationOutbox)).scalars().all()


def _miembro(db, escena, clave):
    m = (
        db.query(TeamMember)
        .filter(
            TeamMember.team_id == escena["team"].id,
            TeamMember.user_id == escena[clave].id,
        )
        .one()
    )
    db.refresh(m)
    _limpiar(db)
    return m


def _poner_vencimiento(db, miembro, valor):
    miembro.expires_at = valor
    db.commit()
    db.refresh(miembro)
    _limpiar(db)
    db.execute(RevocationOutbox.__table__.delete())


def _por_viewer(filas):
    return {(f.viewer_user_id, f.reason) for f in filas}


def test_acortar_a_quien_comparte_revoca_al_miembro_y_a_sus_viewers(db_session, escena):
    sharer = _miembro(db_session, escena, "sharer")
    assert sharer.expires_at is None

    sharer.expires_at = NOW + timedelta(days=3)
    db_session.flush()

    filas = _filas(db_session)
    assert _por_viewer(filas) == {
        (escena["sharer"].id, "membership_shortened"),
        (escena["viewer"].id, "membership_shortened"),
        (escena["vencido"].id, "membership_shortened"),
    }
    assert len(filas) == 3
    assert all(f.scope_ref is None for f in filas)
    assert (
        escena["team"].id,
        sharer.id,
        "membership_shortened",
    ) in db_session.info[_SHARES_REVOCAR]
    assert [r for _, _, r in db_session.info[_OUTBOX_MEMBRESIAS]] == [
        "membership_shortened"
    ]


def test_acortar_una_fecha_a_otra_anterior_encola(db_session, escena):
    sharer = _miembro(db_session, escena, "sharer")
    _poner_vencimiento(db_session, sharer, NOW + timedelta(days=30))

    sharer.expires_at = (NOW + timedelta(days=2)).replace(tzinfo=timezone.utc)
    db_session.flush()

    assert {f.reason for f in _filas(db_session)} == {"membership_shortened"}
    assert len(_filas(db_session)) == 3


def test_miembro_sin_shares_solo_encola_su_fila(db_session, escena):
    viewer = _miembro(db_session, escena, "viewer")

    viewer.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    assert _por_viewer(_filas(db_session)) == {
        (escena["viewer"].id, "membership_shortened")
    }
    assert not db_session.info.get(_SHARES_REVOCAR)


def test_anterior_desconocido_cuenta_como_acortar(db_session, escena):
    viewer = _miembro(db_session, escena, "viewer")
    _poner_vencimiento(db_session, viewer, NOW + timedelta(days=1))
    db_session.expire(viewer, ["expires_at"])

    viewer.expires_at = NOW + timedelta(days=60)
    db_session.flush()

    assert _por_viewer(_filas(db_session)) == {
        (escena["viewer"].id, "membership_shortened")
    }


@pytest.mark.parametrize("nuevo", [timedelta(days=60), None])
def test_alargar_o_quitar_la_fecha_no_encola(db_session, escena, nuevo):
    sharer = _miembro(db_session, escena, "sharer")
    _poner_vencimiento(db_session, sharer, NOW + timedelta(days=5))

    sharer.expires_at = NOW + nuevo if nuevo is not None else None
    db_session.flush()

    assert _filas(db_session) == []
    assert not db_session.info.get(_SHARES_REVOCAR)
    assert not db_session.info.get(_OUTBOX_MEMBRESIAS)


def test_terminar_y_acortar_en_el_mismo_flush_gana_el_fin(db_session, escena):
    sharer = _miembro(db_session, escena, "sharer")

    sharer.expires_at = NOW + timedelta(days=1)
    sharer.ended_at = utcnow()
    sharer.ended_reason = MembershipEndReason.REMOVED.value
    db_session.flush()

    filas = _filas(db_session)
    assert _por_viewer(filas) == {(escena["sharer"].id, "membership_ended")}
    assert len(filas) == 1
    assert not any(
        r == "membership_shortened"
        for _, _, r in db_session.info.get(_SHARES_REVOCAR, set())
    )


def test_acortar_y_luego_terminar_en_la_misma_transaccion_no_duplica(
    db_session, escena
):
    viewer = _miembro(db_session, escena, "viewer")

    viewer.expires_at = NOW + timedelta(days=1)
    db_session.flush()
    viewer.ended_at = utcnow()
    viewer.ended_reason = MembershipEndReason.REMOVED.value
    db_session.flush()

    filas = [f for f in _filas(db_session) if f.viewer_user_id == escena["viewer"].id]
    assert len(filas) == 1


def test_membresia_ya_terminada_no_encola(db_session, escena):
    viewer = _miembro(db_session, escena, "viewer")
    viewer.ended_at = utcnow()
    viewer.ended_reason = MembershipEndReason.REMOVED.value
    db_session.commit()
    db_session.refresh(viewer)
    _limpiar(db_session)
    db_session.execute(RevocationOutbox.__table__.delete())

    viewer.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    assert _filas(db_session) == []


def test_otro_cambio_del_miembro_no_encola(db_session, escena):
    viewer = _miembro(db_session, escena, "viewer")
    viewer.role = "ADMIN"
    db_session.flush()

    assert _filas(db_session) == []


def test_nunca_entra_otra_marca(db_session, escena):
    sharer = _miembro(db_session, escena, "sharer")
    sharer.expires_at = NOW + timedelta(days=1)
    db_session.flush()

    assert escena["ajeno"].id not in {f.viewer_user_id for f in _filas(db_session)}


def test_rollback_se_lleva_las_filas(db_session, escena):
    sharer = _miembro(db_session, escena, "sharer")
    sharer.expires_at = NOW + timedelta(days=1)
    db_session.flush()
    assert _filas(db_session)

    db_session.rollback()

    assert _filas(db_session) == []
    assert _OUTBOX_MEMBRESIAS not in db_session.info


def test_nada_en_valkey_antes_del_commit_y_after_commit_vacia(db_session, escena):
    espia = StoreEspia()
    sharer = _miembro(db_session, escena, "sharer")
    session_revocation.usar_store(lambda: espia)
    try:
        sharer.expires_at = NOW + timedelta(days=1)
        db_session.flush()
        assert espia.revocadas == []

        db_session.commit()
    finally:
        session_revocation.usar_store(None)

    assert set(espia.revocadas) == {
        (escena["sharer"].id, "membership_shortened"),
        (escena["viewer"].id, "membership_shortened"),
        (escena["vencido"].id, "membership_shortened"),
    }
    assert _filas(db_session) == []
    assert _OUTBOX_MEMBRESIAS not in db_session.info


def test_valkey_caido_deja_la_fila_con_su_reason(
    db_session, escena, sin_esperas, monkeypatch, caplog
):
    class Caido:
        def revoke_all_for_subject(self, *_a, **_k):
            raise ConnectionError("caído")

    metricas = []
    monkeypatch.setattr(
        "app.observability.metrics.record_revocation_marker_failed", metricas.append
    )
    viewer = _miembro(db_session, escena, "viewer")
    session_revocation.usar_store(lambda: Caido())
    try:
        with caplog.at_level(logging.ERROR, logger=session_revocation.__name__):
            viewer.expires_at = NOW + timedelta(days=1)
            db_session.commit()  # nunca propaga
    finally:
        session_revocation.usar_store(None)

    filas = _filas(db_session)
    assert _por_viewer(filas) == {(escena["viewer"].id, "membership_shortened")}
    assert filas[0].attempts == 1 + len(REINTENTOS_ESPERAS)
    assert metricas == ["membership_shortened"]
    registros = [r for r in caplog.records if r.msg == "revocation_marker_failed"]
    assert registros[0].extra_data["reason"] == "membership_shortened"
